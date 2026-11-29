"""Identity tokens: issued by the identity provider, verified everywhere else.

Stand-in for the enterprise IdP + IAM Identity Center trusted token issuer. Tokens are
EdDSA (Ed25519) JWTs, so verifiers hold only the PUBLIC key: the agent/API can verify
a user token but can never mint or alter one.

Two audiences:
- `bi-agent-api`       — the user's session token, presented to the API.
- `bi-agent-executor`  — a short-lived delegated token obtained by TOKEN EXCHANGE
                         (RFC 8693 style) for one run (`rid` claim), presented to the
                         executor. The API cannot use its own token at the executor,
                         and an executor token cannot be reused for another run.
"""

from __future__ import annotations

import base64
import time
import uuid
from dataclasses import dataclass

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ISSUER = "https://idp.bank.example"
API_AUDIENCE = "bi-agent-api"
EXECUTOR_AUDIENCE = "bi-agent-executor"
SESSION_TTL_S = 3600
EXCHANGE_TTL_S = 180
LEEWAY_S = 5


class InvalidToken(PermissionError):
    """Any failure to verify: signature, issuer, audience, expiry, subject or run binding."""


@dataclass(frozen=True)
class Claims:
    sub: str
    aud: str
    iss: str
    exp: int
    jti: str
    rid: str | None = None
    act: str | None = None  # the service acting on the user's behalf (token exchange)


def public_key_to_b64(key: Ed25519PublicKey) -> str:
    raw = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.urlsafe_b64encode(raw).decode()


def public_key_from_b64(data: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(data))


def sign(private_key: Ed25519PrivateKey, sub: str, aud: str, ttl_s: int, **extra: object) -> str:
    now = int(time.time())
    payload = {"iss": ISSUER, "sub": sub, "aud": aud, "iat": now, "nbf": now, "exp": now + ttl_s,
               "jti": uuid.uuid4().hex, **{k: v for k, v in extra.items() if v is not None}}
    return jwt.encode(payload, private_key, algorithm="EdDSA")


class TokenVerifier:
    """Verifies with the issuer's public key only. Rejects alg confusion by pinning EdDSA."""

    def __init__(self, public_key: Ed25519PublicKey, audience: str, issuer: str = ISSUER):
        self.public_key = public_key
        self.audience = audience
        self.issuer = issuer

    def verify(self, token: str, run_id: str | None = None) -> Claims:
        if not token:
            raise InvalidToken("missing token")
        try:
            p = jwt.decode(token, self.public_key, algorithms=["EdDSA"], audience=self.audience,
                           issuer=self.issuer, leeway=LEEWAY_S,
                           options={"require": ["exp", "iat", "sub", "aud", "iss", "jti"]})
        except jwt.ExpiredSignatureError as e:
            raise InvalidToken("token expired") from e
        except jwt.InvalidAudienceError as e:
            raise InvalidToken("token audience not accepted here") from e
        except jwt.InvalidIssuerError as e:
            raise InvalidToken("untrusted issuer") from e
        except jwt.InvalidSignatureError as e:
            raise InvalidToken("invalid signature") from e
        except jwt.PyJWTError as e:
            raise InvalidToken(f"invalid token: {type(e).__name__}") from e
        if not isinstance(p.get("sub"), str) or "@" not in p["sub"]:
            raise InvalidToken("invalid subject")
        if run_id is not None and p.get("rid") != run_id:
            raise InvalidToken("token is bound to a different run")
        return Claims(sub=p["sub"], aud=self.audience, iss=p["iss"], exp=p["exp"], jti=p["jti"],
                      rid=p.get("rid"), act=p.get("act"))
