"""What the gateway shim asks of the server beside its own routes."""

from fastapi import Depends


def register_zacto_routes(app, require_auth):
    @app.get("/zacto/state", dependencies=[Depends(require_auth)])
    async def state(session: str = ""):
        """Whether the mandates check is in the registry that runs, and what the
        session still does: its turn, and what goes on behind it (a desk run)."""
        from src.agent.tools import ToolRegistry
        from src.api.state import _get_session_service
        from src.run_store.runtime import _ACTIVE_RUNS, _ACTIVE_RUNS_LOCK

        service = _get_session_service()
        with _ACTIVE_RUNS_LOCK:
            runs = any(owner == session for owner, _ in _ACTIVE_RUNS.values())
        return {
            "mandates": "zacto_mandates" in ToolRegistry.execute.__code__.co_names,
            "turn": bool(service) and session in service._active_tasks,
            "background": runs or bool(service and service.background_tasks(session)) or bool(service and session in service._wake_timers),
        }

