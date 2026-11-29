"""API-side access to the identity provider: verify session tokens, exchange for executor tokens.

The API holds the IdP's PUBLIC key and its own client credentials - never a signing key.
Tokens obtained here live only in memory for the duration of a run: they are never put
into LangGraph state, checkpoints, prompts, logs or audit records.
"""

from __future__ import annotations

import os
from typing import Protocol

import httpx

from bi_agent.identity.idp import IdentityProvider
from bi_agent.identity.tokens import API_AUDIENCE, Claims, InvalidToken, TokenVerifier, public_key_from_b64


class TokenBroker(Protocol):
    def verify_session(self, token: str) -> Claims: ...

    def exchange(self, session_token: str, run_id: str) -> str: ...


class LocalBroker:
    """In-process IdP (tests, single-process dev). The API still only *calls* the IdP."""

    def __init__(self, idp: IdentityProvider, client_id: str = "bi-agent-api", client_secret: str | None = None):
        self._idp = idp
        self._verifier = TokenVerifier(idp.public_key, API_AUDIENCE)
        self._client_id = client_id
        self._client_secret = client_secret or os.environ.get("BI_AGENT_API_CLIENT_SECRET", "dev-api-secret")

    def verify_session(self, token: str) -> Claims:
        return self._verifier.verify(token)

    def exchange(self, session_token: str, run_id: str) -> str:
        return self._idp.exchange(session_token, self._client_id, self._client_secret, run_id)


class HttpBroker:
    def __init__(self, base_url: str, client_id: str, client_secret: str, timeout: float = 5.0):
        self._http = httpx.Client(base_url=base_url, timeout=timeout)
        self._client_id, self._client_secret = client_id, client_secret
        key = self._http.get("/public-key").raise_for_status().json()["x"]
        self._verifier = TokenVerifier(public_key_from_b64(key), API_AUDIENCE)

    def verify_session(self, token: str) -> Claims:
        return self._verifier.verify(token)

    def exchange(self, session_token: str, run_id: str) -> str:
        r = self._http.post("/exchange", json={"subject_token": session_token, "client_id": self._client_id,
                                               "client_secret": self._client_secret, "run_id": run_id})
        if r.status_code != 200:
            raise InvalidToken(r.json().get("detail", "token exchange failed"))
        return r.json()["access_token"]
