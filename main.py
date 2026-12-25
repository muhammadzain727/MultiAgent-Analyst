"""Compatibility ASGI entry point; use app.main:app for new deployments."""

from app.main import app

__all__ = ["app"]
