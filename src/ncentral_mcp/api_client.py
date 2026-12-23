# Copyright 2026 MSPbots.ai
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Async client for the N-central REST API (API-Service)."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from ._json import error_envelope

logger = logging.getLogger("ncentral_mcp.api")

_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=5.0)
_MAX_RETRIES = 2
_MAX_BACKOFF_SECONDS = 20.0
# Whole-call budget including retries; the gateway times a tool call out at 120s.
_CALL_BUDGET_SECONDS = 100.0

# One connection pool for the process. It never holds credentials: the
# Authorization header is built per request from the caller's own token, so
# sharing the pool across tenants is safe.
_shared_http_client: httpx.AsyncClient | None = None


class _RejectAllCookies(DefaultCookiePolicy):
    """Never store or send a cookie: the HTTP client is shared by every tenant."""

    def set_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False

    def return_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False


def _no_cookies() -> CookieJar:
    # A plain CookieJar: httpx uses it as is (an httpx.Cookies would be copied into a default jar).
    return CookieJar(policy=_RejectAllCookies())


def _get_shared_http_client() -> httpx.AsyncClient:
    global _shared_http_client
    if _shared_http_client is None:
        _shared_http_client = httpx.AsyncClient(cookies=_no_cookies(), timeout=_TIMEOUT)
    return _shared_http_client


# status_code -> (error code, retryable). 0 means no HTTP response at all
# (connection error or timeout).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def classify_status(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    if status_code >= 400:
        return "invalid_argument", False
    return "upstream_error", True


class NcentralError(Exception):
    """``retryable`` / ``refused`` override the status-based defaults (set for writes)."""

    def __init__(self, status_code: int, message: str, *, retryable: bool | None = None, refused: bool | None = None):
        self.status_code = status_code
        self.message = message
        self.retryable = retryable
        self.refused = refused
        super().__init__(f"N-central API error {status_code}: {message}")

    def to_envelope(self) -> str:
        code, retryable = classify_status(self.status_code)
        return error_envelope(code, self.message, retryable if self.retryable is None else self.retryable)


UNSURE = "The change may have executed. Check the current state before sending it again."
NOT_EXECUTED = "Not executed: N-central rate-limited the request. Wait a moment, then send it again."


@dataclass(frozen=True)
class NcentralCredentials:
    server_url: str
    jwt: str

    def __repr__(self) -> str:  # never leak the token into logs or tracebacks
        return f"NcentralCredentials(server_url={self.server_url!r}, jwt=<redacted>)"


class NcentralClient:
    """N-central API wrapper for one caller's User-API Token (JWT).

    The JWT is exchanged for a short-lived access token on first use. The access
    token lives only on this instance, which serves a single MCP request; nothing
    is cached across requests.
    """

    def __init__(self, credentials: NcentralCredentials, http_client: httpx.AsyncClient | None = None):
        self._credentials = credentials
        self._http = http_client
        self.server_url = credentials.server_url.rstrip("/")
        self._token: str | None = None
        self.wrote = False  # a change request has been put on the wire

    def _client(self) -> httpx.AsyncClient:
        return self._http or _get_shared_http_client()

    def _redact(self, text: str, secrets: tuple[str, ...] = ()) -> str:
        text = text.replace(self._credentials.jwt, "[REDACTED]")
        text = text.replace(self._token, "[REDACTED]") if self._token else text
        for secret in secrets:
            if secret and len(secret) >= 3:
                text = text.replace(secret, "[REDACTED]")
        return text

    async def _authenticate(self) -> str:
        url = f"{self.server_url}/api/auth/authenticate"
        headers = {"Authorization": f"Bearer {self._credentials.jwt}", "Accept": "application/json"}
        try:
            resp = await self._client().post(url, headers=headers)
        except httpx.TimeoutException as e:
            raise NcentralError(0, "Timed out reaching the N-central server (authenticate)") from e
        except httpx.RequestError as e:
            raise NcentralError(0, f"Network error reaching the N-central server (authenticate): {type(e).__name__}") from e
        logger.info("ncentral_api method=POST path=api/auth/authenticate status=%s", resp.status_code)
        if resp.status_code in (400, 401, 403):
            raise NcentralError(
                401,
                "N-central rejected the User-API Token (JWT). Generate a new one for an API-only user "
                "(Administration > User Management > Users > API Access) and check the user has MFA disabled.",
            )
        if resp.status_code in (404, 405):
            raise NcentralError(
                400,
                f"No N-central API-Service answered at {self.server_url}/api (HTTP {resp.status_code}); "
                "check X-Ncentral-Server-Url is the N-central server root.",
            )
        if resp.status_code >= 400:
            raise NcentralError(resp.status_code, _error_message(resp, "api/auth/authenticate", self._redact))
        data = _parse_body(resp)
        tokens = data.get("tokens") if isinstance(data, dict) else None
        access = tokens.get("access") if isinstance(tokens, dict) else None
        token = access.get("token") if isinstance(access, dict) else None
        if not token:
            raise NcentralError(502, "N-central authenticate response had no access token")
        return token

    async def _bearer(self, renew: bool = False) -> str:
        if renew or not self._token:
            self._token = await self._authenticate()
        return self._token

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await self.request("GET", path, params=params)

    async def post(self, path: str, body: Any = None) -> Any:
        return await self.request("POST", path, body=body)

    async def put(self, path: str, body: Any) -> Any:
        return await self.request("PUT", path, body=body)

    async def patch(self, path: str, body: Any) -> Any:
        return await self.request("PATCH", path, body=body)

    async def delete(self, path: str, body: Any = None) -> Any:
        return await self.request("DELETE", path, body=body)

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        *,
        read_only: bool = False,
        headers: dict[str, str] | None = None,
        auth: str = "token",
        content: str | None = None,
        content_type: str | None = None,
        secrets: tuple[str, ...] = (),
    ) -> Any:
        """Call ``{server}/api/{path}``; on 401 gets a new access token once and retries.

        ``read_only`` marks a POST that only reads (treated like a GET). ``auth`` is "token" (the access
        token), "jwt" (the caller's User-API Token, for the sign-in call) or "none" (no Authorization header).
        ``secrets`` are values that must never appear in an error message.
        """
        write = method.upper() != "GET" and not read_only
        if write:  # error text never echoes what the caller sent
            secrets = (*secrets, *_string_leaves(body), *([content] if isinstance(content, str) else ()))
        try:
            token = await self._bearer() if auth == "token" else (self._credentials.jwt if auth == "jwt" else None)
        except NcentralError as e:
            if write:  # nothing has been sent yet
                raise NcentralError(e.status_code, f"Not sent, could not sign in: {e.message}", retryable=e.retryable, refused=True) from e
            raise
        if write:
            self.wrote = True
        extra = {"headers": headers, "content": content, "content_type": content_type}
        resp = await self._send(method, path, params, body, token, write, **extra)
        if resp.status_code == 401 and auth == "token":
            resp = await self._send(method, path, params, body, await self._bearer(renew=True), write, **extra)
        status = resp.status_code
        if write:  # a write is sent once and its redirect is not followed
            if status == 429:
                raise NcentralError(429, NOT_EXECUTED, retryable=True, refused=True)
            if status >= 500 or status == 408 or 300 <= status < 400:
                raise NcentralError(status, f"{UNSURE} (HTTP {status})", retryable=False, refused=False)
            if 200 <= status < 300 and status not in (201, 204) or status == 201 and (resp.content or b"").strip():
                # 204 and an empty 201 (created, nothing to say) are accepted; every other 2xx must carry JSON
                if not (resp.content and resp.content.strip()):
                    raise NcentralError(status, f"{UNSURE} (empty response)", retryable=False, refused=False)
                if _is_raw(_parse_body(resp)):
                    raise NcentralError(status, f"{UNSURE} (response is not JSON)", retryable=False, refused=False)
        if status >= 400:
            raise NcentralError(status, self._redact(_error_message(resp, path, lambda t: self._redact(t, secrets)), secrets))
        return _parse_body(resp)

    async def _send(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None,
        body: Any,
        token: str | None,
        write: bool | None = None,
        *,
        headers: dict[str, str] | None = None,
        content: str | None = None,
        content_type: str | None = None,
    ) -> httpx.Response:
        write = method.upper() != "GET" if write is None else write
        url = f"{self.server_url}/api/{path.strip('/')}" if path.strip("/") else f"{self.server_url}/api"
        query = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        hdrs = {k: v for k, v in (headers or {}).items() if k.lower() not in ("authorization", "content-type")}
        hdrs["Accept"] = "application/json"
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if content is not None and content_type:
            hdrs["Content-Type"] = content_type
        started = time.monotonic()
        attempt = 0
        while True:
            t0 = time.monotonic()
            resp: httpx.Response | None = None
            error: NcentralError | None = None
            try:
                resp = await self._client().request(
                    method, url, params=query, json=body if body is not None and content is None else None,
                    content=content, headers=hdrs, follow_redirects=False,
                )
                status = resp.status_code
            except httpx.TimeoutException:
                status, error = 0, NcentralError(0, f"Timed out calling N-central ({method} {path})")
            except httpx.RequestError as e:
                status = 0
                error = NcentralError(0, f"Network error calling N-central ({method} {path}): {type(e).__name__}")

            logger.info(
                "ncentral_api method=%s path=%s status=%s ms=%d attempt=%d",
                method, path, status, (time.monotonic() - t0) * 1000, attempt,
            )

            # Only reads are retried; a write is sent once (a 429 is reported as not executed).
            retryable = method.upper() == "GET" and (status == 429 or status == 0 or status >= 500)
            if retryable and attempt < _MAX_RETRIES:
                delay = _retry_delay(resp, attempt)
                if time.monotonic() - started + delay < _CALL_BUDGET_SECONDS:
                    attempt += 1
                    await asyncio.sleep(delay)
                    continue
            if error is not None:
                if write and status == 0:
                    error = NcentralError(0, f"{UNSURE} ({error.message})", retryable=False, refused=False)
                raise error
            assert resp is not None
            return resp


def _retry_delay(resp: httpx.Response | None, attempt: int) -> float:
    if resp is not None:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), _MAX_BACKOFF_SECONDS))
            except ValueError:
                pass
    return min(float(2**attempt), _MAX_BACKOFF_SECONDS)


def _parse_body(resp: httpx.Response) -> Any:
    if not resp.content or not resp.content.strip():
        return None
    try:
        return resp.json()
    except ValueError:
        return {"raw_response": resp.text[:2000]}


def _error_message(resp: httpx.Response, path: str, scrub=lambda t: t) -> str:  # noqa: ANN001
    """Vendor reason; ``scrub`` removes secrets before the text is cut to length."""
    fallback = f"N-central returned HTTP {resp.status_code} for {path}"
    try:
        payload = resp.json()
    except ValueError:
        text = resp.text.strip()
        if text.lstrip().startswith("<"):  # an HTML error page says nothing useful
            return fallback
        return f"{fallback}: {scrub(text)[:300]}" if text else fallback
    if isinstance(payload, dict):
        parts = [scrub(str(payload[k])) for k in ("message", "error", "detail") if isinstance(payload.get(k), str) and payload[k]][:1]
        errors = payload.get("errors")
        if isinstance(errors, list):
            parts += [scrub(str(e.get("message", e)) if isinstance(e, dict) else str(e)) for e in errors]
        if parts:
            return f"{fallback}: {' - '.join(parts)[:500]}"
    return fallback


def _is_raw(data: Any) -> bool:
    return isinstance(data, dict) and set(data) == {"raw_response"}


class GeneratedClient:
    """Adapter for spec-generated tools (tools/generated.py): one generic request.

    Generated paths carry the spec's ``/api`` prefix, which ``NcentralClient`` adds itself.
    Same policy as the hand-written tools: a write is sent once (never retried, no redirect
    followed); a 429 is reported as not executed, anything unclear as "may have executed".
    """

    def __init__(self, client: NcentralClient) -> None:
        self._client = client

    async def request(self, method: str, path: str, *, params=None, json_body=None, headers=None, scopes=None,
                      read_only: bool = False, content=None, content_type=None, **_unused: Any) -> Any:
        if path != "/api" and not path.startswith("/api/"):
            raise NcentralError(400, "Invalid path")
        # scopes: ["jwt"] signs in with the caller's User-API Token, ["none"] sends no Authorization header
        auth = "jwt" if scopes == ["jwt"] else "none" if scopes == ["none"] else "token"
        return await self._client.request(
            method, path[len("/api"):], params=params or None, body=json_body, read_only=read_only, headers=headers,
            auth=auth, content=content, content_type=content_type, secrets=_secret_values(json_body, content),
        )


def _string_leaves(o: Any) -> list[str]:
    """Every string value (4+ characters) inside a request body."""
    if isinstance(o, str):
        return [o] if len(o) >= 4 else []
    if isinstance(o, dict):
        return [x for v in o.values() for x in _string_leaves(v)]
    if isinstance(o, list):
        return [x for v in o for x in _string_leaves(v)]
    return []


_SECRET_KEY = re.compile(r"pass|secret|token|pwd", re.IGNORECASE)


def _secret_values(body: Any, content: Any) -> tuple[str, ...]:
    """Credentials the caller put in a request body: kept out of every error message."""
    found = [content] if isinstance(content, str) else []
    if isinstance(body, dict):
        found += [v for k, v in body.items() if isinstance(v, str) and _SECRET_KEY.search(str(k))]
    return tuple(found)
