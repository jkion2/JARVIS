"""Google Tasks: the user's to-do list, synced with the Google Tasks app on their phone.

Note: the Tasks API only stores a due *date*. A time of day sent to it is dropped, so for
"remind me at 6pm" the model should use set_reminder, which is exact to the minute.

complete_task matches tasks by title rather than ID: task IDs are long random strings,
and small models copy those unreliably. Matching words like "milk" is robust.
"""

from datetime import date as Date
from typing import Any

from pydantic import BaseModel, Field

from jarvis.google import TASKS_API_URL
from jarvis.skills import NoParams
from jarvis.skills.google_skill import GoogleSkill


class GoogleTasksSkill(GoogleSkill):
    @property
    def tasks_url(self) -> str:
        return f"{TASKS_API_URL}/lists/{self.ctx.settings.google_tasklist_id}/tasks"

    async def open_tasks(self) -> list[dict[str, Any]]:
        data = await self.google.request(
            "GET",
            self.tasks_url,
            params={"showCompleted": "false", "showHidden": "false", "maxResults": 100},
        )
        tasks = data.get("items", [])
        # Dated tasks first (soonest first), then undated ones in list order.
        return sorted(
            tasks, key=lambda t: (t.get("due") is None, t.get("due") or "", t.get("position", ""))
        )


def format_task(task: dict[str, Any]) -> str:
    line = f"- {task.get('title') or '(untitled)'}"
    if task.get("due"):
        line += f" (due {Date.fromisoformat(task['due'][:10]):%a %b %d})"
    return line


class ListTasks(GoogleTasksSkill):
    name = "list_tasks"
    description = "List the user's open to-do items from Google Tasks."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        tasks = await self.open_tasks()
        if not tasks:
            return "The to-do list is empty."
        return "Open tasks:\n" + "\n".join(format_task(t) for t in tasks)


class AddTaskParams(BaseModel):
    title: str = Field(min_length=1, description="The to-do item, e.g. 'Buy milk'.")
    due_date: Date | None = Field(
        default=None, description="YYYY-MM-DD if the user gave a day it's due."
    )
    notes: str | None = Field(default=None, description="Extra details, if any.")


class AddTask(GoogleTasksSkill):
    name = "add_task"
    description = (
        "Add an item to the user's Google Tasks to-do list (syncs to their phone). "
        "Use for 'add X to my to-do list', 'I need to ...'. Tasks have a due date but no "
        "time; for a specific time use set_reminder."
    )
    Params = AddTaskParams

    async def run(self, params: AddTaskParams) -> str:
        body: dict[str, Any] = {"title": params.title}
        if params.due_date:
            body["due"] = f"{params.due_date.isoformat()}T00:00:00.000Z"  # API's required format
        if params.notes:
            body["notes"] = params.notes
        created = await self.google.request("POST", self.tasks_url, json=body)
        return "Added to Google Tasks: " + format_task(created).removeprefix("- ")


class CompleteTaskParams(BaseModel):
    title: str = Field(
        min_length=1, description="The task's title or a distinctive word from it, e.g. 'milk'."
    )


class CompleteTask(GoogleTasksSkill):
    name = "complete_task"
    description = "Mark a to-do item in Google Tasks as done, found by its title."
    Params = CompleteTaskParams

    async def run(self, params: CompleteTaskParams) -> str:
        query = params.title.strip().lower()
        tasks = await self.open_tasks()
        exact = [t for t in tasks if (t.get("title") or "").strip().lower() == query]
        matches = exact or [t for t in tasks if query in (t.get("title") or "").lower()]
        if not matches:
            return f"Error: no open task matching {params.title!r}."
        if len(matches) > 1:
            options = "\n".join(format_task(t) for t in matches)
            return f"Several tasks match {params.title!r}; ask the user which one:\n{options}"
        task = matches[0]
        await self.google.request(
            "PATCH", f"{self.tasks_url}/{task['id']}", json={"status": "completed"}
        )
        return f"Marked done: {task.get('title')}"
