"""ASGI entry point: `uvicorn bi_agent.api.main:app`."""

from bi_agent.api.app import create_app

app = create_app()
