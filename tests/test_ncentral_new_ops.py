"""Tools generated for the operations without a hand-written tool, and the write rules of old and new change tools.

Offline: httpx.AsyncClient.send is replaced, nothing reaches the vendor.
"""
import json
import logging

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from ncentral_mcp import server as srv
from ncentral_mcp.api_client import GeneratedClient, NcentralClient, NcentralCredentials
from ncentral_mcp.tools import generated as G, generated_shape
from ncentral_mcp.tools.generated_ops import OPS

JWT = "jwt-secret-value"
CREDS = NcentralCredentials("https://nc.example.test", JWT)
BY = {o["name"]: o for o in OPS}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    import asyncio

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)


def _upstream(monkeypatch, handler):
    """Fake N-central. Sign-in (POST /api/auth/authenticate with the JWT) answers a normal access token."""
    calls = []

    async def send(self, request, **kw):
        await request.aread()
        calls.append(request)
        if request.url.path == "/api/auth/authenticate" and request.headers.get("authorization") == f"Bearer {JWT}" and handler.__name__ != "raw":
            return httpx.Response(200, json={"tokens": {"access": {"token": "acc-1"}}}, request=request)
        r = handler(request)
        if isinstance(r, Exception):
            raise r
        r.request = request
        return r

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return calls


def _api(calls):
    return [c for c in calls if not (c.url.path == "/api/auth/authenticate" and c.headers.get("authorization") == f"Bearer {JWT}")]


def _app():
    app = FastMCP("t")
    G.register(app, lambda: GeneratedClient(NcentralClient(CREDS)), check_grant=lambda n: True,
               guard=generated_shape.guard, shape=generated_shape.shape)
    return app


async def _call(app, name, args=None):
    out = await app.call_tool(name, args or {})
    out = out[0] if isinstance(out, tuple) else out
    return json.loads(out[0].text)


CUSTOMER = {"customerName": "Acme", "contactFirstName": "A", "contactLastName": "B"}


# ---- classes, gating, descriptions ----

async def test_classes_and_counts():
    tools = {t.name: t for t in await _app().list_tools()}
    assert set(tools) == set(BY)
    by_cls = {c: {n for n, o in BY.items() if o["cls"] == c} for c in ("read", "restricted_read", "write", "high_risk")}
    assert {"ncentral_list_users", "ncentral_list_user_roles", "ncentral_get_user_role"} <= by_cls["restricted_read"]
    assert {"ncentral_create_service_organization", "ncentral_create_customer", "ncentral_create_site", "ncentral_add_user_role",
            "ncentral_modify_org_custom_property_default", "ncentral_validate_psa_credentials"} <= by_cls["write"]
    for t in tools.values():
        assert t.meta["requiresExplicitGrant"] is True
        assert "[not yet tested with a live account]" in t.description
        assert "confirm" not in t.inputSchema["properties"]
    ann = {n: t.annotations for n, t in tools.items()}
    assert ann["ncentral_create_customer"].readOnlyHint is False and ann["ncentral_create_customer"].destructiveHint is False
    assert ann["ncentral_modify_org_custom_property_default"].destructiveHint is True
    assert ann["ncentral_list_users"].readOnlyHint is True and ann["ncentral_get_custom_psa_ticket"].readOnlyHint is True


async def test_change_descriptions_say_what_changes_and_undo():
    tools = {t.name: t for t in await _app().list_tools()}
    for n in ("ncentral_create_service_organization", "ncentral_create_customer", "ncentral_create_site", "ncentral_add_user_role"):
        assert "Cannot be undone" in tools[n].description
    assert "previous values are not kept" in tools["ncentral_modify_org_custom_property_default"].description
    assert "Changes no N-central data" in tools["ncentral_validate_psa_credentials"].description
    for n in ("ncentral_list_users", "ncentral_list_user_roles", "ncentral_get_user_role"):
        assert "[sensitive data" in tools[n].description and "withheld" in tools[n].description


async def test_secret_tools_describe_plain_text_first():
    tools = {t.name: t for t in await _app().list_tools()}
    assert G.SECRET_TOOLS == {"ncentral_authenticate", "ncentral_refresh_tokens"}
    for n in G.SECRET_TOOLS:
        assert tools[n].description.startswith("Returns a password / secret in plain text.")
        assert BY[n]["cls"] == "high_risk" and "[sensitive data" not in tools[n].description
        assert tools[n].annotations.readOnlyHint is False
    assert "lifetime" in json.dumps(tools["ncentral_authenticate"].inputSchema)
    assert "lifetime" in json.dumps(tools["ncentral_refresh_tokens"].inputSchema)


# ---- secret tools: raw sign-in, uncapped result, nothing in logs or errors ----

async def test_authenticate_uses_the_jwt_and_returns_a_long_token_whole(monkeypatch, caplog):
    long_access, long_refresh = "A" * 3000, "R" * 1500
    seen = []

    def raw(request):
        seen.append(request)
        return httpx.Response(200, json={"tokens": {"access": {"token": long_access, "expirySeconds": 300}, "refresh": {"token": long_refresh}}})

    _upstream(monkeypatch, raw)
    with caplog.at_level(logging.DEBUG):
        data = await _call(_app(), "ncentral_authenticate", {"x_access_expiry_override": "600"})
    assert data["tokens"]["access"]["token"] == long_access and data["tokens"]["refresh"]["token"] == long_refresh
    assert len(seen) == 1 and seen[0].headers["authorization"] == f"Bearer {JWT}"
    assert seen[0].headers["X-ACCESS-EXPIRY-OVERRIDE"] == "600"
    assert long_access[:50] not in caplog.text and long_refresh[:50] not in caplog.text and JWT not in caplog.text


async def test_refresh_sends_the_token_as_text_without_authorization_and_never_logs_or_echoes_it(monkeypatch, caplog):
    refresh = "refresh-token-" + "x" * 700
    seen = []

    def raw(request):
        seen.append(request)
        return httpx.Response(200, json={"tokens": {"access": {"token": "N" * 900}}})

    _upstream(monkeypatch, raw)
    with caplog.at_level(logging.DEBUG):
        data = await _call(_app(), "ncentral_refresh_tokens", {"body": refresh})
    assert data["tokens"]["access"]["token"] == "N" * 900
    assert seen[0].content == refresh.encode() and seen[0].headers["content-type"].startswith("text/plain")
    assert "authorization" not in seen[0].headers
    assert refresh not in caplog.text

    def bad(request):
        return httpx.Response(401, json={"message": f"invalid refresh token {refresh}"})

    bad_raw = lambda r: bad(r)  # noqa: E731
    bad_raw.__name__ = "raw"
    _upstream(monkeypatch, bad_raw)
    data = await _call(_app(), "ncentral_refresh_tokens", {"body": refresh})
    assert refresh not in json.dumps(data) and "REDACTED" in data["error"]["message"]


async def test_authenticate_failure_does_not_echo_the_jwt(monkeypatch):
    def raw(request):
        return httpx.Response(400, json={"message": f"bad {JWT}"})

    _upstream(monkeypatch, raw)
    data = await _call(_app(), "ncentral_authenticate")
    assert JWT not in json.dumps(data)


async def test_tokens_do_not_leak_through_other_tools(monkeypatch):
    page = {"data": [{"customerId": 1, "customerName": "A", "registrationToken": "reg-secret", "accessToken": "acc-secret"}], "totalItems": 1}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=page))
    text = json.dumps(await _call(_app(), "ncentral_list_customers_full"))
    assert "reg-secret" not in text and "acc-secret" not in text and "customerName" in text
    # a secret tool is the only place where a long string is not cut; any other tool still cuts it
    assert len(json.loads(G.render({"title": "x" * 5000}))["title"]) <= G.MAX_STR + 1
    assert len(json.loads(G.render({"tokens": {"access": "x" * 5000}}, strict=False, cap=False))["tokens"]["access"]) == 5000


# ---- restricted reads ----

USERS = {"data": [{"userId": 1, "firstName": "Ann", "lastName": "Lee", "userName": "alee", "email": "a@lee.test", "phone": "555",
                   "isLocked": False, "roleIds": [2], "loggedInUser": True, "customProperties": [{"propertyName": "x", "value": "y"}]}],
         "pageNumber": 1, "totalPages": 2, "totalItems": 3}


async def test_user_list_withholds_username_email_phone_and_cannot_be_narrowed(monkeypatch):
    calls = _upstream(monkeypatch, lambda r: httpx.Response(200, json=USERS))
    app = _app()
    data = await _call(app, "ncentral_list_users", {"org_unit_id": "5", "page_size": 20})
    text = json.dumps(data)
    for bad in ("alee", "a@lee.test", "555", "customProperties", "loggedInUser"):
        assert bad not in text
    assert data["data"][0]["firstName"] == "Ann"
    assert "page_number=2" in data["summary"]["next_page"]  # paging continues
    names = {p["py"] for p in BY["ncentral_list_users"]["params"]} | {p["py"] for p in BY["ncentral_list_user_roles"]["params"]}
    assert not names & {"select", "sort_by", "sort_order", "filter_id", "filter"}
    q = _api(calls)[-1].url.params
    assert set(q) == {"pageSize"} and q["pageSize"] == "20"
    for bad in (0, 51, -1):
        assert (await _call(app, "ncentral_list_users", {"org_unit_id": "5", "page_size": bad}))["error"]["code"] == "invalid_argument"


async def test_property_defaults_do_not_return_values(monkeypatch):
    body = {"data": {"propertyId": 4, "propertyName": "Pw", "value": "hunter2", "enumeratedValues": [{"propertyValue": "hunter3", "customerId": 1}]}}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=body))
    text = json.dumps(await _call(_app(), "ncentral_get_device_custom_property_default", {"org_unit_id": "1", "property_id": "4"}))
    assert "hunter" not in text and "propertyName" in text
    org = {"propertyId": 4, "defaultValue": "hunter2", "enumeratedValueList": ["hunter3"], "propertyName": "Pw"}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=org))
    text = json.dumps(await _call(_app(), "ncentral_get_org_custom_property_default", {"org_unit_id": "1", "property_id": "4"}))
    assert "hunter" not in text and "propertyName" in text


async def test_contacts_of_a_service_org_are_withheld(monkeypatch):
    so = {"soId": "1", "soName": "MSP", "contactEmail": "x@y.z", "contactFirstName": "Q", "phone": "1", "city": "Oslo"}
    _upstream(monkeypatch, lambda r: httpx.Response(200, json=so))
    data = await _call(_app(), "ncentral_get_service_organization", {"so_id": "1"})
    assert data == {"soId": "1", "soName": "MSP", "city": "Oslo"}


async def test_ticket_info_is_restricted_read_sent_once_and_hides_credentials(monkeypatch):
    assert BY["ncentral_get_custom_psa_ticket"]["cls"] == "restricted_read"
    assert "free-text" in [t for t in await _app().list_tools() if t.name == "ncentral_get_custom_psa_ticket"][0].description
    calls = _upstream(monkeypatch, lambda r: httpx.Response(503, json={"message": "down hunter2"}))
    data = await _call(_app(), "ncentral_get_custom_psa_ticket", {"custom_psa_ticket_id": "9", "body": {"username": "u", "password": "hunter2"}})
    assert data["error"]["retryable"] is True and "hunter2" not in json.dumps(data)
    assert len(_api(calls)) == 1  # a POST is never retried


# ---- change tools: sent once, outcome stated ----

NEW_WRITE = ("ncentral_create_customer", {"so_id": "3", "body": CUSTOMER})


@pytest.mark.parametrize("make", [
    lambda r: httpx.Response(500, json={"message": "boom"}),
    lambda r: httpx.Response(502),
    lambda r: httpx.Response(408),
    lambda r: httpx.Response(302, headers={"Location": "https://elsewhere.test/x"}),
    lambda r: httpx.Response(307, headers={"Location": "https://elsewhere.test/x"}),
    lambda r: httpx.Response(200, content=b""),
    lambda r: httpx.Response(200, content=b"<html>ok</html>"),
    lambda r: httpx.ReadTimeout("slow"),
    lambda r: httpx.RemoteProtocolError("disconnected"),
    lambda r: httpx.ConnectError("reset"),
], ids=["500", "502", "408", "302", "307", "empty200", "nonjson200", "timeout", "disconnect", "connect"])
async def test_new_write_unknown_outcome(monkeypatch, make):
    calls = _upstream(monkeypatch, make)
    data = await _call(_app(), *NEW_WRITE)
    assert data["error"]["retryable"] is False
    assert "may already have been carried out" in data["error"]["message"] or "may have executed" in data["error"]["message"]
    assert len(_api(calls)) == 1 and all(c.url.host == "nc.example.test" for c in calls)  # once, redirect not followed


async def test_new_write_429_and_4xx_and_success(monkeypatch):
    calls = _upstream(monkeypatch, lambda r: httpx.Response(429, headers={"Retry-After": "1"}))
    data = await _call(_app(), *NEW_WRITE)
    assert data["error"]["retryable"] is True and "Nothing was changed" in data["error"]["message"] and len(_api(calls)) == 1
    _upstream(monkeypatch, lambda r: httpx.Response(400, json={"message": "customerName already exists"}))
    data = await _call(_app(), *NEW_WRITE)
    assert "customerName already exists" in data["error"]["message"] and data["error"]["retryable"] is False
    _upstream(monkeypatch, lambda r: httpx.Response(201, json={"customerId": 77}))
    assert await _call(_app(), *NEW_WRITE) == {"customerId": 77}


async def test_sign_in_failure_before_a_write_says_not_sent(monkeypatch):
    async def send(self, request, **kw):
        raise httpx.ConnectError("down", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    data = await _call(_app(), *NEW_WRITE)
    assert "Not sent" in data["error"]["message"]


async def test_validate_psa_credentials_body_not_in_errors(monkeypatch):
    _upstream(monkeypatch, lambda r: httpx.Response(400, json={"message": "bad password hunter2"}))
    data = await _call(_app(), "ncentral_validate_psa_credentials", {"psa_type": "3", "body": {"username": "u", "password": "hunter2"}})
    assert "hunter2" not in json.dumps(data) and data["error"]["code"] == "invalid_argument"


async def test_modify_default_property_204_is_ok(monkeypatch):
    calls = _upstream(monkeypatch, lambda r: httpx.Response(204))
    data = await _call(_app(), "ncentral_modify_org_custom_property_default", {"org_unit_id": 5, "body": {"propertyId": 1, "defaultValue": "v"}})
    assert data == {"ok": True} and _api(calls)[0].method == "PUT"


# ---- old hand-written change tools (full server, unchanged tools) ----

OLD_WRITES = [
    ("ncentral_update_org_custom_property", {"orgUnitId": 5, "propertyId": 1, "value": "v"}),
    ("ncentral_update_device_custom_property", {"deviceId": 5, "propertyId": 1, "value": "v"}),
    ("ncentral_delete_maintenance_windows", {"scheduleIds": [1], "confirm": True}),
]


@pytest.fixture
def full(monkeypatch):
    mcp = srv.create_mcp_server(check_grant=lambda n: True)
    token = srv._credentials_var.set(CREDS)
    yield mcp
    srv._credentials_var.reset(token)


@pytest.mark.parametrize("name,args", OLD_WRITES)
@pytest.mark.parametrize("make,unsure", [
    (lambda r: httpx.Response(500), True),
    (lambda r: httpx.Response(408), True),
    (lambda r: httpx.Response(302, headers={"Location": "https://elsewhere.test/"}), True),
    (lambda r: httpx.Response(200, content=b""), True),
    (lambda r: httpx.Response(200, content=b"not json"), True),
    (lambda r: httpx.ReadTimeout("slow"), True),
    (lambda r: httpx.RemoteProtocolError("gone"), True),
])
async def test_old_write_unknown_outcome(monkeypatch, full, name, args, make, unsure):
    calls = _upstream(monkeypatch, make)
    data = await _call(full, name, args)
    err = data["error"]
    assert err["retryable"] is False and "may have executed" in err["message"]
    assert len(_api(calls)) == 1


@pytest.mark.parametrize("name,args", OLD_WRITES)
async def test_old_write_429_and_4xx(monkeypatch, full, name, args):
    calls = _upstream(monkeypatch, lambda r: httpx.Response(429))
    err = (await _call(full, name, args))["error"]
    assert err["retryable"] is True and "Not executed" in err["message"] and len(_api(calls)) == 1
    _upstream(monkeypatch, lambda r: httpx.Response(400, json={"message": "value too long"}))
    err = (await _call(full, name, args))["error"]
    assert "value too long" in err["message"] and err["retryable"] is False


async def test_old_tools_are_unchanged_names_and_unguarded(full):
    names = {t.name for t in await full.list_tools()}
    old = {"ncentral_health", "ncentral_list_devices", "ncentral_get_registration_token", "ncentral_update_org_custom_property",
           "ncentral_create_direct_task", "ncentral_delete_maintenance_windows"}
    assert old <= names
    tools = {t.name: t for t in await full.list_tools()}
    assert not (tools["ncentral_health"].meta or {}).get("requiresExplicitGrant")


# ---- any 2xx answer to a change must be JSON (204 may be empty); no body value in error text ----

@pytest.mark.parametrize("status", [200, 201, 202])
@pytest.mark.parametrize("content", [b"", b"created"])
async def test_old_and_new_writes_2xx_empty_or_non_json_is_unknown(monkeypatch, full, status, content):
    if status == 201 and not content:
        pytest.skip("an empty 201 is a success (see test_empty_201_is_success)")
    _upstream(monkeypatch, lambda r: httpx.Response(status, content=content))
    err = (await _call(full, "ncentral_update_org_custom_property", {"orgUnitId": 5, "propertyId": 1, "value": "v"}))["error"]
    assert err["retryable"] is False and "may have executed" in err["message"]
    _upstream(monkeypatch, lambda r: httpx.Response(status, content=content))
    data = await _call(_app(), *NEW_WRITE)
    assert data["error"]["retryable"] is False and "carried out" in data["error"]["message"]


async def test_204_is_success_for_old_and_new(monkeypatch, full):
    _upstream(monkeypatch, lambda r: httpx.Response(204))
    assert (await _call(full, "ncentral_update_org_custom_property", {"orgUnitId": 5, "propertyId": 1, "value": "v"}))["updated"] is True
    assert await _call(_app(), *NEW_WRITE) == {"ok": True}


async def test_old_write_error_text_does_not_echo_values(monkeypatch, full):
    _upstream(monkeypatch, lambda r: httpx.Response(400, json={"message": "invalid value supersecret-value"}))
    for name, args in (("ncentral_update_org_custom_property", {"orgUnitId": 5, "propertyId": 1, "value": "supersecret-value"}),
                       ("ncentral_update_device_custom_property", {"deviceId": 5, "propertyId": 1, "value": "supersecret-value"})):
        assert "supersecret-value" not in json.dumps(await _call(full, name, args))


async def test_new_write_error_text_does_not_echo_body_values(monkeypatch):
    _upstream(monkeypatch, lambda r: httpx.Response(400, json={"message": "bad Lastname-Xyz and default-Val"}))
    app = _app()
    data = await _call(app, "ncentral_create_service_organization", {"body": {"soName": "S", "contactFirstName": "F", "contactLastName": "Lastname-Xyz"}})
    assert "Lastname-Xyz" not in json.dumps(data)
    data = await _call(app, "ncentral_modify_org_custom_property_default", {"org_unit_id": 5, "body": {"propertyId": 1, "defaultValue": "default-Val"}})
    assert "default-Val" not in json.dumps(data)


async def test_direct_task_credential_not_echoed(monkeypatch, full):
    _upstream(monkeypatch, lambda r: httpx.Response(400, json={"message": "bad credentials pw-Hunter22"}))
    args = {"name": "task-one", "deviceId": 5, "itemId": 1, "taskType": "AutomationPolicy", "customerId": 2,
            "credential": {"type": "CustomCredentials", "username": "someuser", "password": "pw-Hunter22"}}
    text = json.dumps(await _call(full, "ncentral_create_direct_task", args))
    assert "pw-Hunter22" not in text and "error" in text


async def test_lifecycle_effects_say_what_is_overwritten():
    tools = {t.name: t for t in await _app().list_tools()}
    assert "previous values are not kept" in tools["ncentral_put_asset_lifecycle_info"].description
    assert "write the old values back" in tools["ncentral_patch_asset_lifecycle_info"].description


async def test_empty_201_is_success(monkeypatch, full):
    _upstream(monkeypatch, lambda r: httpx.Response(201, content=b""))
    data = await _call(full, "ncentral_create_org_unit_access_group", {"orgUnitId": 3, "groupName": "g", "groupDescription": "d"})
    assert data["created"] is True
