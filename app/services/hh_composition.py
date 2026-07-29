"""Shared composition for HH sessions and their remote-display lifecycle."""

from app.services.hh_display import HTTPDisplayOrchestrator
from app.services.hh_sessions import HHSessions


def build_hh_sessions(settings, session_factory, *, display_orchestrator=None):
    """Build one fail-closed HH service consistently for every entrypoint."""

    orchestrator = display_orchestrator
    if getattr(settings, "hh_auth_enabled", False) and orchestrator is None:
        orchestrator = HTTPDisplayOrchestrator(
            settings.hh_display_orchestrator_url,
            settings.hh_display_orchestrator_token,
            settings.hh_display_public_base_url,
        )
    return HHSessions(
        session_factory,
        public_base_url=getattr(
            settings, "public_base_url", "https://example.invalid"
        ),
        display_orchestrator=orchestrator,
        max_global_sessions=getattr(settings, "hh_auth_max_global_sessions", 4),
        max_sessions_per_user=getattr(
            settings, "hh_auth_max_sessions_per_user", 1
        ),
        token_retention_seconds=getattr(
            settings, "hh_login_token_retention_seconds", 86400
        ),
    )
