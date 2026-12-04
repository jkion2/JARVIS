import json

from jarvis.habits import REFLECT_EVERY, Habits
from jarvis.llm import ChatMessage
from tests.conftest import FakeLLM


class ReflectingLLM:
    def __init__(self, notes: list[str]) -> None:
        self.notes = notes
        self.prompts: list[str] = []

    async def chat(self, messages, tools, *, schema=None):
        from jarvis.llm import LLMResponse

        self.prompts.append(messages[-1].content)
        return LLMResponse(ChatMessage(role="assistant", content=json.dumps({"notes": self.notes})))


async def test_usual_tasks_are_counted_in_code(db, clock) -> None:
    habits = Habits(db, clock)
    for _ in range(3):
        await habits.observe("pc", "play some music", "Play Ol' reliable on Spotify.", True)
    await habits.observe("pc", "open david", "Open my DM with David", True)  # once: not a habit
    await habits.observe("pc", "close tabs", "close all tabs", False)  # failed: not counted
    await habits.observe("pc", "close tabs", "close all tabs", False)
    usual = await habits.usual_tasks()
    assert len(usual) == 1 and usual[0].startswith('"play ol\' reliable on spotify" (3 times')


async def test_reflection_writes_a_profile_sir_can_prune(db, clock) -> None:
    llm = ReflectingLLM(["Plays Ol' reliable late at night.", "Likes very short replies."])
    habits = Habits(db, clock, llm)  # type: ignore[arg-type]
    assert await habits.summary() == ""
    for i in range(REFLECT_EVERY):
        await habits.observe("answer", f"question {i}")
    assert habits.due
    assert await habits.reflect() == llm.notes
    assert not habits.due
    assert "question 3" in llm.prompts[0]
    summary = await habits.summary()
    assert "1. Plays Ol' reliable late at night." in summary
    assert await habits.forget(1) == "Plays Ol' reliable late at night."
    assert await habits.profile() == ["Likes very short replies."]
    await habits.forget_all()
    assert await habits.profile() == [] and await habits.usual_tasks() == []


async def test_brain_logs_requests_and_shows_habits(db, clock, ctx) -> None:
    from jarvis.brain import Brain
    from jarvis.skills import SkillRegistry

    habits = Habits(db, clock)
    await habits.db.kv_set("habit_profile", json.dumps(["Likes very short replies."]))
    llm = FakeLLM([ChatMessage(role="assistant", content="Hello, sir.")])
    brain = Brain(
        llm, db, SkillRegistry([]), clock, home="Orlando", history_messages=10,
        max_tool_rounds=3, habits=habits,
    )  # fmt: skip
    assert await brain.respond(1, "hi") == "Hello, sir."
    system = llm.calls[-1][0][0].content
    assert "Likes very short replies." in system
    assert [e.said for e in await habits._events()] == ["hi"]
