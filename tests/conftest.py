import pytest

from bi_agent.stack import build_local


@pytest.fixture()
def stack():
    return build_local()


@pytest.fixture()
def agent(stack):
    return stack.agent


@pytest.fixture()
def core(stack):
    return stack.core


class Chat:
    """Drive a conversation through the same entry points the API uses (IdP login -> executor)."""

    def __init__(self, stack, username):
        self.agent = stack.agent
        self.session = stack.session(username)
        self.p = self.session.principal
        self.c = self.agent.store.create(self.p.principal_ref)
        self.results = []

    def ask(self, q, kind="question", key=None):
        turn, conv, _ = self.agent.store.accept_turn(self.c.conversation_id, self.p.principal_ref, self.c.version, q,
                                                    key, kind=kind)
        r = self.agent.run_turn(self.session, conv, turn)
        self.results.append(r)
        return r

    def undo(self):
        return self.ask("UNDO", kind="undo")

    @property
    def active(self):
        return self.agent.store.active_request(self.c)


@pytest.fixture()
def chat(stack):
    def make(user="cfo"):
        return Chat(stack, user)
    return make


@pytest.fixture()
def P():
    from bi_agent.security.authz import DEMO_PRINCIPALS
    return DEMO_PRINCIPALS
