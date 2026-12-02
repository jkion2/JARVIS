"""Google Calendar + Tasks access for the owner's account (OAuth, Desktop-app flow)."""

from jarvis.google.auth import SCOPES, GoogleAuth, GoogleAuthError
from jarvis.google.client import CALENDAR_API_URL, TASKS_API_URL, GoogleAPIError, GoogleClient

__all__ = [
    "CALENDAR_API_URL",
    "SCOPES",
    "TASKS_API_URL",
    "GoogleAPIError",
    "GoogleAuth",
    "GoogleAuthError",
    "GoogleClient",
]
