"""A verified user session as seen by the API and agent.

`principal` is resolved by the EXECUTOR from the token subject (whoami) - the API never
constructs permissions itself. The session token lives only in memory for the request.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from bi_agent.identity.broker import TokenBroker
from bi_agent.security.authz import Principal


@dataclass
class UserSession:
    principal: Principal
    session_token: str = field(repr=False)
    broker: TokenBroker = field(repr=False)

    @property
    def principal_ref(self) -> str:
        return self.principal.principal_ref
