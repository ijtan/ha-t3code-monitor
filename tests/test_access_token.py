"""Pairing credentials are exchanged; bearer tokens are verified and used as issued."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Self

import pytest

from custom_components.t3code.errors import T3ClientError, T3ScopeError
from custom_components.t3code.t3_client import BEARER_TOKEN_MIN_LENGTH, T3Client

BASE = "https://t3.example"
PAIRING_CREDENTIAL = "ABCDEF234567"
BEARER = "eyJ" + "b" * 200 + "." + "s-_" * 30
SNAPSHOT = {"threads": [], "snapshotSequence": 7}


class _FakeResponse:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self.status = status
        self._payload = payload

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def raise_for_status(self) -> None:
        assert self.status < 400

    async def json(self) -> Any:
        return self._payload


class _FakeSession:
    """Answer the three HTTP endpoints a credential check may touch."""

    def __init__(
        self, session_state: Any = None, *, exchanged_token: str = "exchanged"
    ) -> None:
        self.session_state = session_state
        self.exchanged_token = exchanged_token
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.exchanged: list[str] = []

    def post(self, url: str, *, data: dict[str, str], headers: dict[str, str]) -> Any:
        self.requests.append(("POST", url, headers))
        self.exchanged.append(data["subject_token"])
        return _FakeResponse(
            {"access_token": self.exchanged_token, "scope": "orchestration:read"}
        )

    def get(self, url: str, *, headers: dict[str, str]) -> Any:
        self.requests.append(("GET", url, headers))
        if url.endswith("/api/auth/session"):
            return _FakeResponse(self.session_state)
        if headers["Authorization"] not in (
            f"Bearer {BEARER}",
            f"Bearer {self.exchanged_token}",
        ):
            return _FakeResponse({}, status=401)
        return _FakeResponse(SNAPSHOT)

    @property
    def paths(self) -> list[str]:
        return [url.removeprefix(BASE) for _method, url, _headers in self.requests]


def _session_state(*scopes: str, permissions: list[str] | None = None) -> dict:
    state: dict[str, Any] = {"authenticated": True, "scopes": list(scopes)}
    if permissions is not None:
        state["permissions"] = permissions
    return state


def _accept(session: _FakeSession, credential: str) -> str:
    return asyncio.run(T3Client.access_token_for(session, BASE, credential))  # type: ignore[arg-type]


def test_pairing_credential_is_exchanged_then_validated() -> None:
    session = _FakeSession()

    token = _accept(session, f"  {PAIRING_CREDENTIAL}  ")

    assert token == "exchanged"
    assert session.exchanged == [PAIRING_CREDENTIAL]
    assert session.paths == ["/oauth/token", "/api/orchestration/shell"]


def test_read_only_bearer_token_is_used_as_issued_without_exchange() -> None:
    session = _FakeSession(_session_state("orchestration:read"))

    token = _accept(session, BEARER + "\n")

    assert token == BEARER
    assert session.exchanged == []
    assert session.paths == ["/api/auth/session", "/api/orchestration/shell"]
    assert all(
        headers["Authorization"] == f"Bearer {BEARER}"
        for _method, _url, headers in session.requests
    )


def test_bearer_token_may_also_carry_diagnostics_read() -> None:
    session = _FakeSession(
        _session_state(
            "orchestration:read",
            permissions=["orchestration:read", "diagnostics:read"],
        )
    )

    assert _accept(session, BEARER) == BEARER


@pytest.mark.parametrize(
    "session_state",
    [
        _session_state("orchestration:read", "orchestration:operate"),
        _session_state(
            "orchestration:read",
            permissions=["orchestration:read", "filesystem:write"],
        ),
    ],
)
def test_bearer_token_that_can_do_more_than_read_is_refused(
    session_state: dict[str, Any],
) -> None:
    session = _FakeSession(session_state)

    with pytest.raises(T3ScopeError, match="also grants") as raised:
        _accept(session, BEARER)

    assert BEARER not in str(raised.value)
    assert session.paths == ["/api/auth/session"]


def test_refusal_names_a_few_scopes_and_never_echoes_malformed_ones() -> None:
    broad = [
        "orchestration:read",
        "access:write",
        "filesystem:write",
        "orchestration:operate",
        "settings:write",
        "terminal:operate",
        "<script>alert(1)</script>",
    ]
    session = _FakeSession(_session_state(*broad))

    with pytest.raises(T3ScopeError) as raised:
        _accept(session, BEARER)

    message = str(raised.value)
    assert "access:write, filesystem:write, orchestration:operate, settings:write" in (
        message
    )
    assert "2 more" in message
    assert "script" not in message


def test_bearer_token_without_orchestration_read_is_refused() -> None:
    session = _FakeSession(_session_state("diagnostics:read"))

    with pytest.raises(T3ScopeError, match="does not grant orchestration:read"):
        _accept(session, BEARER)


def test_bearer_token_with_unreported_scopes_is_refused() -> None:
    session = _FakeSession({"authenticated": True})

    with pytest.raises(T3ScopeError, match="did not report"):
        _accept(session, BEARER)


def test_unauthenticated_bearer_token_is_refused_before_the_shell_read() -> None:
    session = _FakeSession({"authenticated": False, "auth": {}})

    with pytest.raises(
        T3ClientError, match="did not accept the bearer token"
    ) as raised:
        _accept(session, BEARER)

    assert not isinstance(raised.value, T3ScopeError)
    assert session.paths == ["/api/auth/session"]


@pytest.mark.parametrize(
    "session_state",
    [
        None,
        {"authenticated": True, "scopes": "orchestration:read"},
        {"authenticated": True, "scopes": ["orchestration:read", 5]},
    ],
)
def test_invalid_session_description_is_refused(session_state: Any) -> None:
    session = _FakeSession(session_state)

    with pytest.raises(T3ClientError):
        _accept(session, BEARER)

    assert session.paths == ["/api/auth/session"]


@pytest.mark.parametrize("separator", [" ", "\n", "\r\n", "\t", '"'])
def test_malformed_bearer_token_is_refused_without_any_request(separator: str) -> None:
    session = _FakeSession(_session_state("orchestration:read"))
    credential = f"Bearer{separator}{BEARER}"

    with pytest.raises(T3ClientError, match="Paste only the token") as raised:
        _accept(session, credential)

    assert BEARER not in str(raised.value)
    assert session.requests == []


def test_threshold_separates_pairing_codes_from_bearer_tokens() -> None:
    assert len(PAIRING_CREDENTIAL) < BEARER_TOKEN_MIN_LENGTH <= len(BEARER)


def test_config_flow_has_a_translated_error_for_scope_refusals() -> None:
    integration_path = Path(__file__).parents[1] / "custom_components" / "t3code"
    strings = json.loads((integration_path / "strings.json").read_text())
    english = json.loads((integration_path / "translations" / "en.json").read_text())

    assert strings == english
    for section in ("config", "options"):
        assert "bearer_token_scope" in strings[section]["error"]
        assert "invalid_pairing_credential" in strings[section]["error"]
    assert '"bearer_token_scope"' in (integration_path / "config_flow.py").read_text()
