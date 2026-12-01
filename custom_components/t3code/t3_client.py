"""Minimal async T3 Code HTTP and Effect RPC WebSocket client."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit, urlunsplit

from aiohttp import ClientError, ClientSession, WSMsgType

from .const import (
    BEARER_TOKEN_ALLOWED_SCOPES,
    ORCHESTRATION_PROTOCOL_HEADER,
    ORCHESTRATION_PROTOCOL_VERSION,
    RPC_SERVER_GET_USAGE_SUMMARY,
    RPC_SUBSCRIBE_SERVER_CONFIG,
    RPC_SUBSCRIBE_SHELL,
    SCOPE_ORCHESTRATION_READ,
)
from .errors import T3ClientError, T3PermissionError, T3ScopeError, request_failure

_LOGGER = logging.getLogger(__name__)
RPC_TIMEOUT = 120
# One-time pairing credentials are 12-character codes; bearer session tokens are
# signed and several hundred characters long, so length tells them apart.
BEARER_TOKEN_MIN_LENGTH = 32
# RFC 6750 token syntax: nothing that could break out of the Authorization header.
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_SCOPE_NAME = re.compile(r"[a-z][a-z-]*:[a-z][a-z-]*")
_MAX_LISTED_SCOPES = 4


class DpopProofSigner(Protocol):
    """Minimum DPoP interface required by an environment client."""

    def create_proof(
        self, method: str, url: str, access_token: str | None = None
    ) -> str: ...


def _shell_subscription_request(request_id: str, after_sequence: int) -> dict[str, Any]:
    """Build a request using T3's Effect RPC JSON wire format."""
    return {
        "_tag": "Request",
        "id": request_id,
        "tag": RPC_SUBSCRIBE_SHELL,
        "payload": {
            "afterSequence": after_sequence,
            "requestCompletionMarker": True,
        },
        "headers": [],
    }


def _shell_chunk_items(
    frame: dict[str, Any], request_id: str
) -> list[dict[str, Any]] | None:
    """Decode one matching Effect RPC stream chunk, ignoring unrelated frames."""
    if frame.get("_tag") != "Chunk" or not _request_id_matches(
        frame.get("requestId"), request_id
    ):
        return None
    values = frame.get("values")
    if not isinstance(values, list):
        raise T3ClientError("T3 Code sent an invalid shell WebSocket chunk")
    if not all(isinstance(item, dict) for item in values):
        raise T3ClientError("T3 Code sent an invalid shell WebSocket event")
    return values


def _scope_list(scopes: frozenset[str]) -> str:
    """Name a few scopes for a diagnostic, never echoing malformed server text."""
    named = sorted(scope for scope in scopes if _SCOPE_NAME.fullmatch(scope))
    listed = named[:_MAX_LISTED_SCOPES]
    remaining = len(scopes) - len(listed)
    if remaining:
        listed.append(f"{remaining} more")
    return ", ".join(listed)


def _rpc_request(
    request_id: str, method: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Build a unary or streaming request in Effect RPC's JSON format."""
    return {
        "_tag": "Request",
        "id": request_id,
        "tag": method,
        "payload": payload,
        "headers": [],
    }


def _request_id_matches(value: Any, request_id: str) -> bool:
    """Match Effect's decimal-string ids and numeric ids seen in HAR exports."""
    return str(value) == request_id


def _authorization_failure(exit_value: dict[str, Any]) -> str | None:
    """Return the missing permission when an Effect RPC failed authorization."""
    cause = exit_value.get("cause")
    for failure in cause if isinstance(cause, list) else [cause]:
        error = failure.get("error") if isinstance(failure, dict) else None
        if (
            isinstance(error, dict)
            and error.get("_tag") == "EnvironmentAuthorizationError"
        ):
            permission = error.get("requiredPermission")
            return permission if isinstance(permission, str) else ""
    return None


def _rpc_exit_value(
    frame: dict[str, Any], request_id: str, method: str = "the request"
) -> Any:
    """Extract a successful unary result or raise a safe RPC error."""
    if frame.get("_tag") != "Exit" or not _request_id_matches(
        frame.get("requestId"), request_id
    ):
        return None
    exit_value = frame.get("exit")
    if not isinstance(exit_value, dict):
        raise T3ClientError("T3 Code returned an invalid RPC response")
    if exit_value.get("_tag") != "Success":
        permission = _authorization_failure(exit_value)
        if permission is not None:
            raise T3PermissionError(method, permission or None)
        raise T3ClientError("T3 Code rejected a read-only usage request")
    return exit_value.get("value")


class T3Client:
    """Read T3 shell state using its authenticated environment endpoints."""

    def __init__(
        self,
        session: ClientSession,
        base_url: str,
        token: str,
        dpop: DpopProofSigner | None = None,
    ) -> None:
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._dpop = dpop
        parts = urlsplit(self._base_url)
        ws_scheme = "wss" if parts.scheme == "https" else "ws"
        self._ws_base = urlunsplit((ws_scheme, parts.netloc, "/ws", "", ""))

    @staticmethod
    async def exchange_pairing_credential(
        session: ClientSession, base_url: str, credential: str
    ) -> str:
        """Exchange a one-time pairing credential for a read-only bearer session."""
        form = {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": credential.strip(),
            "subject_token_type": "urn:t3:params:oauth:token-type:environment-bootstrap",
            "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "scope": "orchestration:read",
            "client_label": "Home Assistant T3 Code",
            "client_device_type": "bot",
        }
        try:
            async with session.post(
                f"{base_url.rstrip('/')}/oauth/token",
                data=form,
                headers={"Accept": "application/json"},
            ) as response:
                if response.status in (400, 401, 403):
                    raise T3ClientError(
                        f"Pairing credential exchange was rejected (HTTP {response.status}). "
                        "It may be expired, already used, or not authorized for orchestration:read."
                    )
                response.raise_for_status()
                payload = await response.json()
        except T3ClientError:
            raise
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            raise request_failure("Pairing credential exchange", err) from err
        token = payload.get("access_token") if isinstance(payload, dict) else None
        granted_scope = payload.get("scope", "") if isinstance(payload, dict) else ""
        if (
            not isinstance(token, str)
            or not token
            or granted_scope != "orchestration:read"
        ):
            raise T3ClientError("T3 Code did not issue the requested read-only session")
        return token

    @staticmethod
    async def access_token_for(
        session: ClientSession, base_url: str, credential: str
    ) -> str:
        """Turn what the user entered into a validated read-only bearer token.

        A one-time pairing credential (short) is exchanged for a session narrowed
        to ``orchestration:read``. A ready bearer token (long), for example from
        ``t3 auth session issue``, is used as it is, so its lifetime is whatever
        the issuer chose, but only once T3 confirms it grants nothing beyond
        ``BEARER_TOKEN_ALLOWED_SCOPES``. Either way the token must be able to
        read the shell snapshot before it is accepted.
        """
        credential = credential.strip()
        if len(credential) < BEARER_TOKEN_MIN_LENGTH:
            token = await T3Client.exchange_pairing_credential(
                session, base_url, credential
            )
            client = T3Client(session, base_url, token)
        else:
            if not _BEARER_TOKEN.fullmatch(credential):
                raise T3ClientError(
                    "The bearer token contains spaces or other characters a token "
                    "cannot have. Paste only the token itself."
                )
            token = credential
            client = T3Client(session, base_url, token)
            await client.require_read_only_session()
        await client.shell_snapshot()
        return token

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"{'DPoP' if self._dpop else 'Bearer'} {self._token}"}

    def _auth_headers(self, method: str, url: str) -> dict[str, str]:
        headers = self.headers
        if self._dpop:
            headers["DPoP"] = self._dpop.create_proof(method, url, self._token)
        return headers

    async def environment_id(self) -> str:
        """Read the public environment descriptor to deduplicate alternate routes."""
        try:
            async with self._session.get(
                f"{self._base_url}/.well-known/t3/environment"
            ) as response:
                response.raise_for_status()
                payload = await response.json()
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            raise request_failure("Environment descriptor request", err) from err
        environment_id = (
            payload.get("environmentId") if isinstance(payload, dict) else None
        )
        if not isinstance(environment_id, str) or not environment_id:
            raise T3ClientError("T3 Code returned an invalid environment descriptor")
        return environment_id

    async def session_scopes(self) -> frozenset[str]:
        """Ask T3 which scopes this client's session really grants."""
        try:
            url = f"{self._base_url}/api/auth/session"
            async with self._session.get(
                url, headers=self._auth_headers("GET", url)
            ) as response:
                response.raise_for_status()
                payload = await response.json()
        except (ClientError, TimeoutError, ValueError) as err:
            raise request_failure("Session request", err) from err
        # T3 answers an unknown, expired, or revoked token with HTTP 200 and
        # ``authenticated: false`` rather than with 401.
        if not isinstance(payload, dict) or payload.get("authenticated") is not True:
            raise T3ClientError(
                "T3 Code did not accept the bearer token. It may be expired, "
                "revoked, or issued by a different environment."
            )
        granted: set[str] = set()
        # ``scopes`` is the coarse legacy view and ``permissions`` what current
        # servers enforce; a token is only as narrow as both together.
        for key in ("scopes", "permissions"):
            values = payload.get(key, [])
            if not isinstance(values, list) or not all(
                isinstance(value, str) for value in values
            ):
                raise T3ClientError("T3 Code returned an invalid session description")
            granted.update(values)
        return frozenset(granted)

    async def require_read_only_session(self) -> None:
        """Refuse a session that cannot read the shell or can do more than read."""
        granted = await self.session_scopes()
        if not granted:
            raise T3ScopeError(
                "T3 Code did not report the bearer token's scopes, so it cannot be "
                "confirmed as read-only. Use a one-time pairing credential instead."
            )
        if SCOPE_ORCHESTRATION_READ not in granted:
            raise T3ScopeError(
                f"The bearer token does not grant {SCOPE_ORCHESTRATION_READ}. "
                f"Issue one with --scope {SCOPE_ORCHESTRATION_READ}."
            )
        excess = granted - BEARER_TOKEN_ALLOWED_SCOPES
        if excess:
            raise T3ScopeError(
                f"The bearer token also grants {_scope_list(excess)}. Home "
                "Assistant only reads, so issue a token limited to "
                f"{', '.join(sorted(BEARER_TOKEN_ALLOWED_SCOPES, reverse=True))}."
            )

    async def shell_snapshot(self) -> dict[str, Any]:
        """Fetch a baseline v2 shell snapshot over authenticated HTTP."""
        try:
            url = f"{self._base_url}/api/orchestration/shell"
            headers = self._auth_headers("GET", url)
            headers[ORCHESTRATION_PROTOCOL_HEADER] = str(ORCHESTRATION_PROTOCOL_VERSION)
            async with self._session.get(url, headers=headers) as response:
                if response.status in (401, 403):
                    raise T3ClientError(
                        "T3 Code rejected the environment token or read scope"
                    )
                if response.status in (400, 426):
                    raise T3ClientError(
                        "T3 Code rejected orchestration protocol "
                        f"{ORCHESTRATION_PROTOCOL_VERSION} (HTTP {response.status}); "
                        "the server version may be incompatible"
                    )
                response.raise_for_status()
                payload = await response.json()
        except T3ClientError:
            raise
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            raise request_failure("Shell snapshot request", err) from err
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("threads"), list)
            or not isinstance(payload.get("snapshotSequence"), int)
        ):
            raise T3ClientError("T3 Code returned an invalid shell snapshot")
        return payload

    async def _websocket_ticket(self) -> str:
        try:
            url = f"{self._base_url}/api/auth/websocket-ticket"
            async with self._session.post(
                url, headers=self._auth_headers("POST", url)
            ) as response:
                if response.status in (401, 403):
                    raise T3ClientError("T3 Code rejected the environment token")
                response.raise_for_status()
                payload = await response.json()
        except T3ClientError:
            raise
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            raise request_failure("WebSocket ticket request", err) from err
        ticket = payload.get("ticket") if isinstance(payload, dict) else None
        if not isinstance(ticket, str) or not ticket:
            raise T3ClientError("T3 Code returned an invalid WebSocket ticket")
        return ticket

    async def _websocket_url(self) -> str:
        ticket = await self._websocket_ticket()
        parts = urlsplit(self._ws_base)
        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path,
                urlencode(
                    {
                        "wsTicket": ticket,
                        "orchestrationProtocol": str(ORCHESTRATION_PROTOCOL_VERSION),
                    }
                ),
                "",
            )
        )

    async def get_usage_summary(self, input: dict[str, str]) -> dict[str, Any]:
        """Read an aggregated provider-usage summary for a date window."""
        result = await self._call_rpc(RPC_SERVER_GET_USAGE_SUMMARY, input)
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("buckets"), list)
            or not isinstance(result.get("sources"), list)
            or not isinstance(result.get("pricing"), dict)
        ):
            raise T3ClientError("T3 Code returned an invalid usage summary")
        return result

    async def _call_rpc(self, method: str, payload: dict[str, Any]) -> Any:
        """Call one read-only unary RPC over an authenticated Effect RPC socket."""
        request_id = "1"
        try:
            async with self._session.ws_connect(
                await self._websocket_url(), heartbeat=30
            ) as ws:
                await ws.send_json(_rpc_request(request_id, method, payload))
                async with asyncio.timeout(RPC_TIMEOUT):
                    async for message in ws:
                        if message.type == WSMsgType.TEXT:
                            try:
                                decoded = json.loads(message.data)
                            except json.JSONDecodeError as err:
                                raise T3ClientError(
                                    "T3 Code sent invalid WebSocket JSON"
                                ) from err
                            frames = decoded if isinstance(decoded, list) else [decoded]
                            for frame in frames:
                                if not isinstance(frame, dict):
                                    continue
                                if frame.get("_tag") == "Ping":
                                    await ws.send_json({"_tag": "Pong"})
                                    continue
                                if frame.get("_tag") == "Exit" and _request_id_matches(
                                    frame.get("requestId"), request_id
                                ):
                                    return _rpc_exit_value(frame, request_id, method)
                                if frame.get("_tag") in {
                                    "Defect",
                                    "ClientProtocolError",
                                }:
                                    raise T3ClientError(
                                        f"T3 Code RPC {method} failed at the protocol level"
                                    )
                        elif message.type in (
                            WSMsgType.CLOSED,
                            WSMsgType.CLOSE,
                            WSMsgType.CLOSING,
                        ):
                            break
                        elif message.type == WSMsgType.ERROR:
                            raise T3ClientError("T3 Code WebSocket connection failed")
        except T3ClientError:
            raise
        except (ClientError, asyncio.TimeoutError, OSError) as err:
            raise request_failure(f"{method} request", err) from err
        raise T3ClientError(f"T3 Code closed the connection during {method}")

    async def subscribe_server_config(self) -> AsyncIterator[list[dict[str, Any]]]:
        """Subscribe to provider limit snapshots and quota-source changes."""
        request_id = "1"
        try:
            async with self._session.ws_connect(
                await self._websocket_url(), heartbeat=30
            ) as ws:
                await ws.send_json(
                    _rpc_request(
                        request_id,
                        RPC_SUBSCRIBE_SERVER_CONFIG,
                        {"usageLimitSources": True},
                    )
                )
                async for message in ws:
                    if message.type == WSMsgType.TEXT:
                        try:
                            decoded = json.loads(message.data)
                        except json.JSONDecodeError as err:
                            raise T3ClientError(
                                "T3 Code sent invalid WebSocket JSON"
                            ) from err
                        frames = decoded if isinstance(decoded, list) else [decoded]
                        for frame in frames:
                            if not isinstance(frame, dict):
                                continue
                            if frame.get("_tag") == "Ping":
                                await ws.send_json({"_tag": "Pong"})
                            elif frame.get("_tag") == "Chunk":
                                if not _request_id_matches(
                                    frame.get("requestId"), request_id
                                ):
                                    continue
                                values = frame.get("values")
                                if not isinstance(values, list) or not all(
                                    isinstance(value, dict) for value in values
                                ):
                                    raise T3ClientError(
                                        "T3 Code sent an invalid server-config event"
                                    )
                                yield values
                                await ws.send_json(
                                    {"_tag": "Ack", "requestId": request_id}
                                )
                            elif frame.get("_tag") == "Exit" and _request_id_matches(
                                frame.get("requestId"), request_id
                            ):
                                raise T3ClientError(
                                    "T3 Code ended the server-config subscription"
                                )
                            elif frame.get("_tag") in {
                                "Defect",
                                "ClientProtocolError",
                            }:
                                raise T3ClientError(
                                    "T3 Code server-config subscription failed"
                                )
                    elif message.type in (
                        WSMsgType.CLOSED,
                        WSMsgType.CLOSE,
                        WSMsgType.CLOSING,
                    ):
                        break
                    elif message.type == WSMsgType.ERROR:
                        raise T3ClientError("T3 Code WebSocket connection failed")
        except T3ClientError:
            raise
        except (ClientError, asyncio.TimeoutError, OSError) as err:
            raise request_failure("Server-config WebSocket connection", err) from err

    async def subscribe_shell(
        self, after_sequence: int
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Subscribe to shell updates, acknowledging each Effect RPC stream chunk."""
        request_id = "1"
        try:
            async with self._session.ws_connect(
                await self._websocket_url(), heartbeat=30
            ) as ws:
                _LOGGER.debug("T3 Code shell WebSocket connected")
                await ws.send_json(
                    _shell_subscription_request(request_id, after_sequence)
                )
                async for message in ws:
                    if message.type == WSMsgType.TEXT:
                        try:
                            decoded = json.loads(message.data)
                        except json.JSONDecodeError as err:
                            raise T3ClientError(
                                "T3 Code sent invalid WebSocket JSON"
                            ) from err
                        frames = decoded if isinstance(decoded, list) else [decoded]
                        for frame in frames:
                            if not isinstance(frame, dict):
                                continue
                            message_type = frame.get("_tag")
                            if message_type == "Ping":
                                await ws.send_json({"_tag": "Pong"})
                            elif message_type == "Chunk":
                                shell_items = _shell_chunk_items(frame, request_id)
                                if shell_items is None:
                                    continue
                                if shell_items:
                                    _LOGGER.debug(
                                        "T3 Code shell WebSocket delivered %d update(s)",
                                        len(shell_items),
                                    )
                                yield shell_items
                                await ws.send_json(
                                    {
                                        "_tag": "Ack",
                                        "requestId": request_id,
                                    }
                                )
                            elif message_type == "Exit" and _request_id_matches(
                                frame.get("requestId"), request_id
                            ):
                                exit_value = frame.get("exit")
                                if (
                                    isinstance(exit_value, dict)
                                    and exit_value.get("_tag") == "Failure"
                                ):
                                    raise T3ClientError(
                                        "T3 Code shell subscription failed"
                                    )
                                return
                            elif message_type in {"Defect", "ClientProtocolError"}:
                                raise T3ClientError(
                                    "T3 Code shell subscription protocol failed"
                                )
                    elif message.type in (
                        WSMsgType.CLOSED,
                        WSMsgType.CLOSE,
                        WSMsgType.CLOSING,
                    ):
                        break
                    elif message.type == WSMsgType.ERROR:
                        raise T3ClientError("T3 Code WebSocket connection failed")
        except T3ClientError:
            raise
        except (ClientError, asyncio.TimeoutError, OSError) as err:
            raise request_failure("Shell WebSocket connection", err) from err
