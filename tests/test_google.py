import json
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from jarvis.google import GoogleAuth, GoogleAuthError
from jarvis.skills import SkillContext, SkillRegistry
from jarvis.skills.builtin.google_calendar import (
    AddEvent,
    AddEventParams,
    ListEvents,
    ListEventsParams,
)
from jarvis.skills.builtin.google_tasks import (
    AddTask,
    AddTaskParams,
    CompleteTask,
    CompleteTaskParams,
    ListTasks,
)
from tests.conftest import write_token

# Frozen clock: Wed 2026-12-02 14:30 EST.

# --- auth ---


async def test_valid_token_is_used_without_refresh(tmp_path: Path) -> None:
    token = tmp_path / "t.json"
    write_token(token, timedelta(hours=1))
    calls: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(calls.append)) as http:  # type: ignore[arg-type]
        assert await GoogleAuth(token).access_token(http) == "access-1"
    assert calls == []


async def test_expired_token_is_refreshed_and_saved(tmp_path: Path) -> None:
    token = tmp_path / "t.json"
    write_token(token, timedelta(minutes=-5))

    def handler(req: httpx.Request) -> httpx.Response:
        form = parse_qs(req.content.decode())
        assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["refresh-1"]
        return httpx.Response(200, json={"access_token": "access-2", "expires_in": 3599})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        auth = GoogleAuth(token)
        assert await auth.access_token(http) == "access-2"
        assert await auth.access_token(http) == "access-2"  # cached now, no second refresh
    saved = json.loads(token.read_text())
    assert saved["token"] == "access-2" and saved["refresh_token"] == "refresh-1"


async def test_revoked_login_gives_clear_error(tmp_path: Path) -> None:
    token = tmp_path / "t.json"
    write_token(token, timedelta(minutes=-5))
    handler = lambda req: httpx.Response(400, json={"error": "invalid_grant"})  # noqa: E731
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(GoogleAuthError, match="jarvis.google.login"):
            await GoogleAuth(token).access_token(http)


async def test_missing_token_gives_clear_error(tmp_path: Path) -> None:
    async with httpx.AsyncClient() as http:
        with pytest.raises(GoogleAuthError, match="Not logged in"):
            await GoogleAuth(tmp_path / "missing.json").access_token(http)


# --- skill enablement ---


async def test_google_skills_hidden_until_logged_in(ctx: SkillContext, google_ctx) -> None:
    google_skills = {"list_calendar_events", "add_calendar_event", "list_tasks", "add_task"}
    assert not google_skills & set(SkillRegistry.discover(ctx).names)
    assert google_skills <= set(SkillRegistry.discover(google_ctx).names)


# --- calendar ---


async def test_list_events(google_ctx: SkillContext, http_handler) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer access-1"
        assert req.url.params["timeMin"] == "2026-12-02T00:00:00-05:00"
        assert req.url.params["timeMax"] == "2026-12-03T00:00:00-05:00"
        return httpx.Response(
            200,
            json={
                "items": [
                    {"summary": "Holiday party", "start": {"date": "2026-12-02"},
                     "end": {"date": "2026-12-03"}},
                    {"summary": "Dentist", "location": "Main St",
                     "start": {"dateTime": "2026-12-02T15:00:00-05:00"},
                     "end": {"dateTime": "2026-12-02T16:00:00-05:00"}},
                ]
            },
        )  # fmt: skip

    http_handler["fn"] = handler
    result = await ListEvents(google_ctx).run(ListEventsParams())
    assert result == (
        "Events Wed Dec 02:\n"
        "- Wed Dec 02 (all day): Holiday party\n"
        "- Wed Dec 02 3:00 PM–4:00 PM: Dentist @ Main St"
    )


async def test_list_events_empty_range(google_ctx: SkillContext, http_handler) -> None:
    http_handler["fn"] = lambda req: httpx.Response(200, json={"items": []})
    result = await ListEvents(google_ctx).run(ListEventsParams(days=3))
    assert result == "No events Wed Dec 02 to Fri Dec 04."


async def test_add_timed_event(google_ctx: SkillContext, http_handler) -> None:
    sent: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        return httpx.Response(200, json=body)  # Google echoes the created event

    http_handler["fn"] = handler
    params = AddEventParams(title="Dentist", date="2026-12-03", time="3pm", duration_minutes=30)
    result = await AddEvent(google_ctx).run(params)
    assert sent[0]["start"] == {"dateTime": "2026-12-03T15:00:00", "timeZone": "America/New_York"}
    assert sent[0]["end"]["dateTime"] == "2026-12-03T15:30:00"
    assert result == "Added to Google Calendar: Thu Dec 03 3:00 PM–3:30 PM: Dentist"


async def test_add_all_day_event_defaults_to_today(google_ctx: SkillContext, http_handler) -> None:
    sent: list[dict] = []
    http_handler["fn"] = lambda req: (
        sent.append(json.loads(req.content)) or httpx.Response(200, json=sent[-1])
    )
    result = await AddEvent(google_ctx).run(AddEventParams(title="Mom's birthday"))
    assert sent[0]["start"] == {"date": "2026-12-02"} and sent[0]["end"] == {"date": "2026-12-03"}
    assert "(all day)" in result


async def test_api_errors_surface_message(google_ctx: SkillContext, http_handler) -> None:
    http_handler["fn"] = lambda req: httpx.Response(
        403, json={"error": {"message": "Calendar API has not been used in project"}}
    )
    registry = SkillRegistry([ListEvents(google_ctx)])
    from jarvis.llm import ToolCall

    result = await registry.execute(ToolCall("list_calendar_events", {}))
    assert "403" in result and "Calendar API has not been used" in result


# --- tasks ---

TASKS = {
    "items": [
        {"id": "a", "title": "Buy milk", "position": "2"},
        {"id": "b", "title": "Pay rent", "due": "2026-12-05T00:00:00.000Z", "position": "1"},
        {"id": "c", "title": "Buy milk frother", "position": "3"},
    ]
}


async def test_list_tasks_dated_first(google_ctx: SkillContext, http_handler) -> None:
    http_handler["fn"] = lambda req: httpx.Response(200, json=TASKS)
    result = await ListTasks(google_ctx).run(ListTasks.Params())
    assert result == ("Open tasks:\n- Pay rent (due Sat Dec 05)\n- Buy milk\n- Buy milk frother")


async def test_add_task_with_due_date(google_ctx: SkillContext, http_handler) -> None:
    sent: list[dict] = []
    http_handler["fn"] = lambda req: (
        sent.append(json.loads(req.content)) or httpx.Response(200, json=sent[-1])
    )
    result = await AddTask(google_ctx).run(AddTaskParams(title="Call bank", due_date="2026-12-04"))
    assert sent[0] == {"title": "Call bank", "due": "2026-12-04T00:00:00.000Z"}
    assert result == "Added to Google Tasks: Call bank (due Fri Dec 04)"


async def test_complete_task_prefers_exact_title(google_ctx: SkillContext, http_handler) -> None:
    patched: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "PATCH":
            patched.append(req.url.path.rsplit("/", 1)[-1])
            assert json.loads(req.content) == {"status": "completed"}
            return httpx.Response(200, json={})
        return httpx.Response(200, json=TASKS)

    http_handler["fn"] = handler
    # "buy milk" matches two titles by substring, but one exactly.
    assert await CompleteTask(google_ctx).run(CompleteTaskParams(title="buy milk")) == (
        "Marked done: Buy milk"
    )
    assert patched == ["a"]


async def test_complete_task_ambiguous_or_missing(google_ctx: SkillContext, http_handler) -> None:
    http_handler["fn"] = lambda req: httpx.Response(200, json=TASKS)
    ambiguous = await CompleteTask(google_ctx).run(CompleteTaskParams(title="milk"))
    assert ambiguous.startswith("Several tasks match") and "frother" in ambiguous
    missing = await CompleteTask(google_ctx).run(CompleteTaskParams(title="laundry"))
    assert missing.startswith("Error: no open task")
