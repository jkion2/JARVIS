"""Notes: facts the user asks JARVIS to remember ("remember that my wifi password is...").

Saved notes are included in the system prompt on every message (see brain.py), so the
model "just knows" them without needing a recall tool. That's simple and reliable while
there are only a few dozen; past that, switch to searching notes on demand.
"""

from pydantic import BaseModel, Field

from jarvis.skills import Skill


class RememberParams(BaseModel):
    text: str = Field(
        min_length=1,
        description="The fact to remember, written as a standalone statement, "
        "e.g. 'The user's wifi password is on the fridge.'",
    )


class Remember(Skill):
    name = "remember"
    description = (
        "Save a fact the user wants you to remember long-term. "
        "Use for 'remember that ...' or when they share a lasting personal detail."
    )
    Params = RememberParams

    async def run(self, params: RememberParams) -> str:
        note_id = await self.ctx.db.add_note(self.ctx.owner_id, params.text)
        return f"Saved note #{note_id}."


class ForgetParams(BaseModel):
    note_id: int = Field(description="The note's # number, as shown in your saved notes.")


class Forget(Skill):
    name = "forget"
    description = "Delete a saved note by its number when the user asks you to forget it."
    Params = ForgetParams

    async def run(self, params: ForgetParams) -> str:
        if await self.ctx.db.delete_note(self.ctx.owner_id, params.note_id):
            return f"Deleted note #{params.note_id}."
        return f"Error: no note #{params.note_id}."
