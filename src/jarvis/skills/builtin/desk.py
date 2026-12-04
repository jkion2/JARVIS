"""The desk list: things to do "when I'm at my desk", brought up when the owner sits down.

Different from reminders, which fire at a time: these wait for the owner to wake the PC,
and the greeting reads them out ("You have two things on your desk list...").
"""

from pydantic import BaseModel, Field

from jarvis.skills import NoParams, Skill


class AddDeskTaskParams(BaseModel):
    text: str = Field(
        min_length=1,
        description="The task, short and imperative, e.g. 'Push the JARVIS commits'.",
    )


class AddDeskTask(Skill):
    name = "add_desk_task"
    description = (
        "Add something to do at the user's desk/PC, for requests like 'when I'm at my desk, "
        "remind me to...', 'next time I'm on my PC...', 'add to my desk list'. "
        "Use set_reminder instead when they give a time."
    )
    Params = AddDeskTaskParams

    async def run(self, params: AddDeskTaskParams) -> str:
        task_id = await self.ctx.db.add_desk_task(params.text)
        return f"Added to the desk list as #{task_id}. It'll come up when they sit down at the PC."


class ListDeskTasks(Skill):
    name = "list_desk_tasks"
    description = "List the open items on the user's desk list (things to do at the PC)."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        tasks = await self.ctx.db.open_desk_tasks()
        if not tasks:
            return "The desk list is empty."
        return "\n".join(f"#{t.id}: {t.text}" for t in tasks)


class CompleteDeskTaskParams(BaseModel):
    task_id: int = Field(description="The task's # number from list_desk_tasks.")


class CompleteDeskTask(Skill):
    name = "complete_desk_task"
    description = "Mark a desk-list item done (by its # number) when the user says it's done."
    Params = CompleteDeskTaskParams

    async def run(self, params: CompleteDeskTaskParams) -> str:
        if await self.ctx.db.complete_desk_task(params.task_id):
            return f"Marked #{params.task_id} done."
        return f"There's no open desk-list item #{params.task_id}."
