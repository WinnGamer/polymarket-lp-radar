"""Application entry point. Telegram handlers live in app.telegram."""
from .telegram.wiring import build_application

__all__ = ["build_application"]
