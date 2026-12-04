"""Sir can see and prune what JARVIS has learned about his habits (see jarvis/habits.py).
The learned notes themselves are in the system prompt, so "what have you learned about
me?" needs no tool; these are for changing them."""

from pydantic import BaseModel, Field

from jarvis.skills import Skill


class ForgetHabitParams(BaseModel):
    number: int = Field(
        default=0,
        description="The learned note's number, as listed under what you've learned about "
        "sir. 0 = forget everything learned about his habits.",
    )


class ForgetHabit(Skill):
    name = "forget_habit"
    description = (
        "Delete something you've learned about sir's habits when he says it's wrong or asks "
        "you to forget it (number 0: forget all of it, only if he asks for exactly that)."
    )
    Params = ForgetHabitParams

    async def run(self, params: ForgetHabitParams) -> str:
        habits = self.ctx.habits
        if habits is None:
            return "Error: habit learning isn't on."
        if params.number == 0:
            await habits.forget_all()
            return "Forgot everything learned about sir's habits."
        gone = await habits.forget(params.number)
        return f"Forgot: {gone}" if gone else f"Error: there's no learned note {params.number}."


class ReflectParams(BaseModel):
    pass


class UpdateHabits(Skill):
    name = "update_habits"
    description = (
        "Re-read sir's recent requests and update what you've learned about his habits now. "
        "Use when he asks you to learn from what he's been doing, or what you've noticed."
    )
    Params = ReflectParams

    async def run(self, params: ReflectParams) -> str:
        if self.ctx.habits is None:
            return "Error: habit learning isn't on."
        notes = await self.ctx.habits.reflect()
        return (
            "Learned so far:\n" + "\n".join(f"{i}. {n}" for i, n in enumerate(notes, 1))
            if notes
            else "Nothing clear yet: too few requests."
        )
