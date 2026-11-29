"""Demo identity provider (stand-in for the enterprise IdP + IAM Identity Center).

Holds the ONLY signing key. Runs as its own service in docker-compose; nothing else in
the system can mint tokens.

- `POST /token`    demo login (username -> session token, audience bi-agent-api).
                   Production: OIDC login at the enterprise IdP.
- `POST /exchange` the API trades a user's session token for a short-lived executor
                   token bound to one run. Requires the API's client credentials, so a
                   stolen user token alone cannot be exchanged. Production analogue:
                   IAM Identity Center `CreateTokenWithIAM` from the trusted application.
- `GET /public-key` verifiers fetch the public key.
"""

from __future__ import annotations

import hmac
import os

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from bi_agent.config import forbid_demo
from bi_agent.identity.tokens import (
    API_AUDIENCE,
    EXCHANGE_TTL_S,
    EXECUTOR_AUDIENCE,
    SESSION_TTL_S,
    InvalidToken,
    TokenVerifier,
    public_key_to_b64,
    sign,
)

# Directory of people who can log in (identity only; entitlements live with the executor).
DEMO_USERS = {
    "cfo": "cfo@bank.example", "west_rm": "west.manager@bank.example", "ca_rm": "ca.manager@bank.example",
    "analyst": "analyst@bank.example", "risk": "risk@bank.example", "fraud": "fraud@bank.example",
}


class IdentityProvider:
    def __init__(self, private_key: Ed25519PrivateKey | None = None, clients: dict[str, str] | None = None):
        forbid_demo("the demo identity provider (username-only login)")
        self._key = private_key or Ed25519PrivateKey.generate()
        self.public_key = self._key.public_key()
        self._clients = clients or {"bi-agent-api": os.environ.get("BI_AGENT_API_CLIENT_SECRET", "dev-api-secret")}
        self._api_verifier = TokenVerifier(self.public_key, API_AUDIENCE)

    def login(self, username: str, ttl_s: int = SESSION_TTL_S) -> str:
        sub = DEMO_USERS.get(username)
        if sub is None:
            raise InvalidToken("unknown user")
        return sign(self._key, sub, API_AUDIENCE, ttl_s)

    def exchange(self, subject_token: str, client_id: str, client_secret: str, run_id: str,
                 ttl_s: int = EXCHANGE_TTL_S) -> str:
        expected = self._clients.get(client_id)
        if expected is None or not hmac.compare_digest(expected, client_secret):
            raise InvalidToken("unknown client")
        claims = self._api_verifier.verify(subject_token)
        if not run_id or len(run_id) > 80:
            raise InvalidToken("invalid run binding")
        return sign(self._key, claims.sub, EXECUTOR_AUDIENCE, ttl_s, rid=run_id, act=client_id)

    # test helper: mint arbitrary tokens (used only by tests to build expired/mis-scoped tokens)
    def _mint(self, sub: str, aud: str, ttl_s: int, **extra: object) -> str:
        return sign(self._key, sub, aud, ttl_s, **extra)


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=64)


class ExchangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject_token: str
    client_id: str
    client_secret: str
    run_id: str


def create_idp_app(idp: IdentityProvider | None = None) -> FastAPI:
    forbid_demo("the demo identity provider (username-only login)")
    idp = idp or IdentityProvider()
    app = FastAPI(title="Demo identity provider", version="1.2.2")
    app.state.idp = idp

    @app.get("/public-key")
    def public_key() -> dict:
        return {"alg": "EdDSA", "crv": "Ed25519", "x": public_key_to_b64(idp.public_key)}

    @app.post("/token")
    def token(body: LoginIn) -> dict:
        try:
            return {"access_token": idp.login(body.username), "token_type": "Bearer", "expires_in": SESSION_TTL_S}
        except InvalidToken as e:
            raise HTTPException(401, str(e)) from None

    @app.post("/exchange")
    def exchange(body: ExchangeIn) -> dict:
        try:
            tok = idp.exchange(body.subject_token, body.client_id, body.client_secret, body.run_id)
        except InvalidToken as e:
            raise HTTPException(401, str(e)) from None
        return {"access_token": tok, "token_type": "Bearer", "expires_in": EXCHANGE_TTL_S}

    return app
