import pytest

from jarvis.brain import Brain
from jarvis.llm import ChatMessage, LLMUnavailableError, ToolCall
from jarvis.memory import Database
from jarvis.skills import SkillContext, SkillRegistry
from tests.conftest import OWNER, AddSkill, FakeClock, FakeLLM


def make_brain(
    llm: FakeLLM, db: Database, ctx: SkillContext, clock: FakeClock, max_tool_rounds: int = 5
) -> Brain:
    return Brain(
        llm,
        db,
        SkillRegistry([AddSkill(ctx)]),
        clock,
        home="Orlando, FL",
        history_messages=10,
        max_tool_rounds=max_tool_rounds,
    )


async def test_plain_reply_is_returned_and_saved(db, ctx, clock) -> None:
    llm = FakeLLM([ChatMessage(role="assistant", content="Hello!")])
    reply = await make_brain(llm, db, ctx, clock).respond(OWNER, "hi")
    assert reply == "Hello!"
    assert [(m.role, m.content) for m in await db.recent_messages(OWNER, 10)] == [
        ("user", "hi"),  # stored without the timestamp prefix
        ("assistant", "Hello!"),
    ]


async def test_current_time_and_home_are_given_to_model(db, ctx, clock) -> None:
    llm = FakeLLM([ChatMessage(role="assistant", content="ok")])
    await make_brain(llm, db, ctx, clock).respond(OWNER, "hi")
    sent, _ = llm.calls[0]
    assert "Orlando, FL" in sent[0].content and "America/New_York" in sent[0].content
    assert sent[-1].content.startswith(
        "[Now: Wednesday 2026-12-02 14:30 EST. Next days: Thu 2026-12-03, Fri 2026-12-04,"
    )
    assert sent[-1].content.endswith("Wed 2026-12-09] hi")


async def test_notes_are_in_system_prompt(db, ctx, clock) -> None:
    await db.add_note(OWNER, "The user's dog is called Rex.")
    llm = FakeLLM([ChatMessage(role="assistant", content="Rex!")])
    await make_brain(llm, db, ctx, clock).respond(OWNER, "what's my dog's name?")
    assert "#1: The user's dog is called Rex." in llm.calls[0][0][0].content


async def test_history_is_sent_to_llm(db, ctx, clock) -> None:
    await db.add_message(OWNER, "user", "my name is Sam")
    await db.add_message(OWNER, "assistant", "Nice to meet you, Sam.")
    llm = FakeLLM([ChatMessage(role="assistant", content="You're Sam.")])
    await make_brain(llm, db, ctx, clock).respond(OWNER, "who am I?")
    sent, _ = llm.calls[0]
    assert [m.role for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[1].content == "my name is Sam"


async def test_tool_call_loop(db, ctx, clock) -> None:
    llm = FakeLLM(
        [
            ChatMessage(role="assistant", tool_calls=(ToolCall("add", {"a": 2, "b": 3}),)),
            ChatMessage(role="assistant", content="2 + 3 = 5"),
        ]
    )
    reply = await make_brain(llm, db, ctx, clock).respond(OWNER, "what is 2+3?")
    assert reply == "2 + 3 = 5"
    second_request, tools = llm.calls[1]
    assert tools[0].name == "add"
    tool_msg = second_request[-1]
    assert (tool_msg.role, tool_msg.tool_name, tool_msg.content) == ("tool", "add", "5")
    # Tool chatter is not persisted — only the user message and final reply.
    assert len(await db.recent_messages(OWNER, 10)) == 2


async def test_bad_tool_arguments_are_fed_back_to_model(db, ctx, clock) -> None:
    llm = FakeLLM(
        [
            ChatMessage(role="assistant", tool_calls=(ToolCall("add", {"a": 2}),)),
            ChatMessage(role="assistant", tool_calls=(ToolCall("add", {"a": 2, "b": 2}),)),
            ChatMessage(role="assistant", content="4"),
        ]
    )
    assert await make_brain(llm, db, ctx, clock).respond(OWNER, "2+2") == "4"
    first_tool_result = llm.calls[1][0][-1]
    assert first_tool_result.content.startswith("Error: invalid arguments")


async def test_tool_loop_is_capped(db, ctx, clock) -> None:
    looping = ChatMessage(role="assistant", tool_calls=(ToolCall("add", {"a": 1, "b": 1}),))
    llm = FakeLLM([looping] * 3)
    reply = await make_brain(llm, db, ctx, clock, max_tool_rounds=3).respond(OWNER, "loop")
    assert "gave up" in reply
    assert len(llm.calls) == 3


async def test_offline_llm_raises_and_saves_nothing(db, ctx, clock) -> None:
    llm = FakeLLM([], available=False)
    with pytest.raises(LLMUnavailableError):
        await make_brain(llm, db, ctx, clock).respond(OWNER, "hello?")
    assert await db.recent_messages(OWNER, 10) == []
