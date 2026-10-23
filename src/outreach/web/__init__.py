"""Phase 2: FastAPI webhooks (AgentMail, Slack, Context.dev) + read-only dashboard."""

from outreach.web.app import create_app

__all__ = ["create_app"]
