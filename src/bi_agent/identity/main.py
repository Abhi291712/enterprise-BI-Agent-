"""Demo identity provider entry point: `uvicorn bi_agent.identity.main:app --port 8090`."""

from bi_agent.identity.idp import create_idp_app

app = create_idp_app()
