"""Review rules for the generated read tools and the old write tools. Offline: httpx is patched, no network."""
import json
import re

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from ncentral_mcp.api_client import GeneratedClient, NcentralClient, NcentralCredentials
from ncentral_mcp.tools import explicit, generated as G, generated_ops as OPSMOD, generated_shape
from ncentral_mcp.tools.generated_ops import OPS

READS = [o for o in OPS if o["cls"] in ("read", "restricted_read")]
CREDS = NcentralCredentials("https://nc.example.test", "jwt-test")


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    import asyncio

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)


def _upstream(monkeypatch, handler):
    calls = []

    async def send(self, request, **kw):
        await request.aread()
        if request.url.path == "/api/auth/authenticate":
            return httpx.Response(200, json={"tokens": {"access": {"token": "tok"}}}, request=request)
        calls.append(request)
        r = handler(request)
        if isinstance(r, Exception):
            raise r
        r.request = request
        return r

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return calls


def _app():
    app = FastMCP("t")
    G.register(app, lambda: GeneratedClient(NcentralClient(CREDS)), check_grant=lambda n: True,
               guard=generated_shape.guard, shape=generated_shape.shape)
    return app


async def _call(app, name, args=None):
    out = await app.call_tool(name, args or {})
    out = out[0] if isinstance(out, tuple) else out
    return json.loads(out[0].text)


def test_all_four_classes_served():
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk") and not G.NEVER_SERVED
    assert {o["cls"] for o in OPS} == {"read", "restricted_read", "write", "high_risk"}


async def test_registered_tools_are_gated_and_marked_untested():
    tools = await _app().list_tools()
    assert len(tools) == len(OPS) and {t.name for t in tools} == {o["name"] for o in OPS}
    for t in tools:
        assert t.meta["requiresExplicitGrant"] is True
        assert "[not yet tested with a live account]" in t.description


async def test_no_check_grant_registers_nothing():
    app = FastMCP("t")
    G.register(app, lambda: None, check_grant=None)
    assert await app.list_tools() == []


def test_withheld_params_not_offered():
    for o in READS:
        names = {p["py"] for p in o["params"]}
        assert not names & {"select", "sort_by", "sort_order"}


def test_drop_pattern_keeps_and_drops():
    r = re.compile(OPSMOD.DROP_PATTERN, re.I)
    for k in ("customerId", "customerName", "deviceId", "description", "cost_centre", "exchangeRate", "taxRate", "_links",
              "street1", "catalog", "licenseType", "uri"):
        assert not r.search(k), k
    for k in ("contactEmail", "contactFirstName", "phone", "lastLoggedInUser", "username", "password", "cost", "customFields",
              "remoteControlUrl", "scriptOutput", "commandLine", "notes", "email_list", "mobile", "logs", "token"):
        assert r.search(k), k


async def test_withheld_fields_not_returned(monkeypatch):
    page = {"data": [{"customerId": 1, "customerName": "A", "contactEmail": "a@b.c", "phone": "1", "customFields": [{"name": "x", "value": "y"}],
                      "nested": {"lastLoggedInUser": "bob", "ok": 1}}], "totalItems": 1}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=page))
    data = await _call(_app(), "ncentral_list_customers_full")
    text = json.dumps(data)
    for bad in ("a@b.c", "phone", "customFields", "bob"):
        assert bad not in text
    assert data["data"][0]["customerName"] == "A" and data["data"][0]["nested"] == {"ok": 1}


async def test_paging_next_page_and_page_size_bound(monkeypatch):
    page = {"data": [{"deviceId": i} for i in range(3)], "pageNumber": 1, "totalPages": 4, "totalItems": 12, "_links": {"nextPage": "/x"}}
    calls = _upstream(monkeypatch, lambda r: httpx.Response(200, json=page))
    app = _app()
    data = await _call(app, "ncentral_list_devices_full", {"page_size": 3})
    assert data["summary"]["has_more"] is True and "page_number=2" in data["summary"]["next_page"]
    assert calls[-1].url.params["pageSize"] == "3"
    n = len(calls)
    for bad in (-1, 0, 51):
        data = await _call(app, "ncentral_list_devices_full", {"page_size": bad})
        assert data["error"]["code"] == "invalid_argument"
    assert len(calls) == n  # refused before any vendor call


async def test_oversized_page_says_how_to_continue(monkeypatch):
    page = {"data": [{"deviceId": i, "longName": "x" * 500} for i in range(50)], "pageNumber": 1, "totalPages": 3}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=page))
    data = await _call(_app(), "ncentral_list_devices_full", {"page_size": 50})
    assert data["truncated"] is True and "smaller page_size" in data["note"]


async def test_explicit_header_hides_tools_without_it():
    from ncentral_mcp.server import create_mcp_server

    mcp = create_mcp_server(check_grant=explicit.opened)
    assert len(await mcp.list_tools()) > len(OPS)  # in-process lists skip the gate; the HTTP path is covered in test_explicit.py
    assert getattr(mcp._mcp_server, "_explicit_tools") >= {o["name"] for o in OPS}


def test_full_headed_tool_list_under_1mb():
    import asyncio

    app = _app()
    tools = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(app.list_tools())
    size = sum(len(t.model_dump_json()) for t in tools)
    from ncentral_mcp.server import create_mcp_server
    full = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(create_mcp_server(check_grant=lambda n: True).list_tools())
    assert sum(len(t.model_dump_json()) for t in full) < 1_000_000 and size < 1_000_000


# ---- old write tools: sent once, no redirect, clear outcome text ----

def _client():
    return NcentralClient(CREDS)


async def test_write_429_not_executed_retryable_and_sent_once(monkeypatch):
    from ncentral_mcp.api_client import NcentralError

    calls = _upstream(monkeypatch, lambda r: httpx.Response(429, json={"message": "slow"}, headers={"Retry-After": "1"}))
    with pytest.raises(NcentralError) as e:
        await _client().patch("devices/5/assets/lifecycle-info", {"cost": 1})
    assert len(calls) == 1
    env = json.loads(e.value.to_envelope())["error"]
    assert env["retryable"] is True and "Not executed" in env["message"]


@pytest.mark.parametrize("status", [500, 502, 302, 307])
async def test_write_unsure_results(monkeypatch, status):
    from ncentral_mcp.api_client import NcentralError

    calls = _upstream(monkeypatch, lambda r: httpx.Response(status, headers={"Location": "https://elsewhere.test/"}))
    with pytest.raises(NcentralError) as e:
        await _client().put("devices/5/custom-properties/1", {"value": "v"})
    assert len(calls) == 1  # redirect not followed, not retried
    env = json.loads(e.value.to_envelope())["error"]
    assert "may have executed" in env["message"] and env["retryable"] is False


async def test_write_empty_200_and_timeout_are_unsure(monkeypatch):
    from ncentral_mcp.api_client import NcentralError

    _upstream(monkeypatch, lambda r: httpx.Response(200, content=b""))
    with pytest.raises(NcentralError) as e:
        await _client().post("devices/maintenance-windows", {"a": 1})
    assert "may have executed" in e.value.message
    _upstream(monkeypatch, lambda r: httpx.ReadTimeout("slow"))
    with pytest.raises(NcentralError) as e:
        await _client().post("devices/maintenance-windows", {"a": 1})
    assert "may have executed" in json.loads(e.value.to_envelope())["error"]["message"]
    assert json.loads(e.value.to_envelope())["error"]["retryable"] is False


async def test_write_4xx_shows_vendor_reason(monkeypatch):
    from ncentral_mcp.api_client import NcentralError

    _upstream(monkeypatch, lambda r: httpx.Response(400, json={"message": "cost must be a number"}))
    with pytest.raises(NcentralError) as e:
        await _client().patch("devices/5/assets/lifecycle-info", {"cost": "x"})
    env = json.loads(e.value.to_envelope())["error"]
    assert "cost must be a number" in env["message"] and env["retryable"] is False


async def test_write_204_still_succeeds(monkeypatch):
    _upstream(monkeypatch, lambda r: httpx.Response(204))
    assert await _client().delete("devices/maintenance-windows", {"scheduleIds": [1]}) is None


async def test_generated_write_envelope_429(monkeypatch):
    calls = _upstream(monkeypatch, lambda r: httpx.Response(429, json={"message": "slow"}))
    app = FastMCP("t")
    G.register(app, lambda: GeneratedClient(NcentralClient(CREDS)), check_grant=lambda n: True)
    data = await _call(app, "ncentral_put_asset_lifecycle_info", {"device_id": "5", "body": {"allNull": False}})
    assert data["error"]["retryable"] is True and "Not carried out" in data["error"]["message"] and len(calls) == 1


# ---- round 2 ----
async def test_has_more_from_links_only(monkeypatch):
    page = {"data": [{"deviceId": 1}], "_links": {"nextPage": "/x"}}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=page))
    data = await _call(_app(), "ncentral_list_devices_full", {})
    assert data["summary"]["has_more"] is True and "page_number=2" in data["summary"]["next_page"]


async def test_over_50_items_names_next_page(monkeypatch):
    page = {"data": [{"deviceId": i} for i in range(60)], "pageNumber": 2}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=page))
    data = await _call(_app(), "ncentral_list_devices_full", {})
    assert "page_size=50" in data["summary"]["rest"] and "page_number=3" in data["summary"]["rest"]


async def test_top_level_array_too_large_has_guidance(monkeypatch):
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=[{"id": i, "x": "y" * 500} for i in range(60)]))
    data = await _call(_app(), "ncentral_api_root", {})
    assert "no paging" in data["rest"] and len(data["items"]) <= 51


@pytest.mark.parametrize("pair", [
    {"propertyName": "Admin Password", "value": "hunter2"},
    {"key": "api-token", "value": "hunter2"},
    {"property": "adminPassword", "display": "hunter2"},
    {"name": "Recovery Key", "value": "hunter2"},
])
async def test_name_value_pairs_hidden(monkeypatch, pair):
    page = {"data": [{"deviceId": 1, "props": [pair, {"propertyName": "Site", "value": "HQ"}]}]}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=page))
    text = json.dumps(await _call(_app(), "ncentral_list_devices_full", {}))
    assert "hunter2" not in text and '"HQ"' in text


def test_drop_pattern_gaps_and_keep_list():
    drop = ["e-mail", "e_mail", "eMail", "comments", "stdout", "taskDescription", "sshKey", "recoveryKey", "encryptionKey", "pin", "authCode",
            "cookie", "bearer", "passphrase", "pwd", "hash", "signature", "salt", "otp", "mfa", "msrp", "mrr", "arr", "deviceLink", "href",
            "partnerUrl", "customer_email", "admin_password"]
    keep = ["_links", "cost_centre", "costCentre", "deviceId", "customerName", "pageNumber", "totalItems", "taxRate", "currency", "exchangeRate",
            "description", "name", "status", "carrier", "pinned_count_x"]
    d = {k: "v" for k in drop}
    out = G.slim(d)
    assert out == {}, out
    assert G.slim({k.lower(): "v" for k in keep if k != "pinned_count_x"}).keys() == {k.lower() for k in keep if k != "pinned_count_x"}


def test_filter_id_not_registered():
    for o in READS:
        assert "filter_id" not in {p["py"] for p in o["params"]}


@pytest.mark.parametrize("status", [408, 500, 302])
async def test_old_write_408_is_unsure(monkeypatch, status):
    _upstream(monkeypatch, lambda r: httpx.Response(status))
    with pytest.raises(Exception) as ei:
        await NcentralClient(CREDS).request("PUT", "/devices/1/assets/lifecycle-info", body={"a": 1})
    env = json.loads(ei.value.to_envelope())["error"]
    assert env["retryable"] is False and "may have executed" in env["message"]
