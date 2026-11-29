import pytest

from bi_agent.llm.rule_based import RuleBasedLLM
from bi_agent.orchestration.workflow import Agent
from bi_agent.security.authz import DEMO_PRINCIPALS
from bi_agent.warehouse.seed import seed


@pytest.fixture()
def agent():
    return Agent(seed(), RuleBasedLLM())


@pytest.fixture()
def P():
    return DEMO_PRINCIPALS


class Chat:
    """Drive a conversation through the same entry points the API uses."""

    def __init__(self, agent, principal):
        self.agent, self.p = agent, principal
        self.c = agent.store.create(principal.principal_ref)
        self.results = []

    def ask(self, q, kind="question", key=None):
        turn, conv, _ = self.agent.store.accept_turn(self.c.conversation_id, self.p.principal_ref, self.c.version, q,
                                                    key, kind=kind)
        r = self.agent.run_turn(self.p, conv, turn)
        self.results.append(r)
        return r

    def undo(self):
        return self.ask("UNDO", kind="undo")

    @property
    def active(self):
        return self.agent.store.active_request(self.c)


@pytest.fixture()
def chat(agent, P):
    def make(user="cfo"):
        return Chat(agent, P[user])
    return make
