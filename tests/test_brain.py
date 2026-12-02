import pytest

from jarvis.brain import Brain
from jarvis.llm import ChatMessage, LLMUnavailableError, ToolCall
from jarvis.memory import Database
from jarvis.skills import SkillRegistry
from tests.conftest import AddSkill, FakeLLM

USER = 1


def make_brain(llm: FakeLLM, db: Database, max_tool_rounds: int = 5) -> Brain:
    return Brain(
        llm, db, SkillRegistry([AddSkill()]), history_messages=10, max_tool_rounds=max_tool_rounds
    )


async def test_plain_reply_is_returned_and_saved(db: Database) -> None:
    llm = FakeLLM([ChatMessage(role="assistant", content="Hello!")])
    reply = await make_brain(llm, db).respond(USER, "hi")
    assert reply == "Hello!"
    assert [(m.role, m.content) for m in await db.recent_messages(USER, 10)] == [
        ("user", "hi"),
        ("assistant", "Hello!"),
    ]


async def test_history_is_sent_to_llm(db: Database) -> None:
    await db.add_message(USER, "user", "my name is Sam")
    await db.add_message(USER, "assistant", "Nice to meet you, Sam.")
    llm = FakeLLM([ChatMessage(role="assistant", content="You're Sam.")])
    await make_brain(llm, db).respond(USER, "who am I?")
    sent, _ = llm.calls[0]
    assert [m.role for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[1].content == "my name is Sam"


async def test_tool_call_loop(db: Database) -> None:
    llm = FakeLLM(
        [
            ChatMessage(role="assistant", tool_calls=(ToolCall("add", {"a": 2, "b": 3}),)),
            ChatMessage(role="assistant", content="2 + 3 = 5"),
        ]
    )
    reply = await make_brain(llm, db).respond(USER, "what is 2+3?")
    assert reply == "2 + 3 = 5"
    second_request, tools = llm.calls[1]
    assert tools[0].name == "add"
    tool_msg = second_request[-1]
    assert (tool_msg.role, tool_msg.tool_name, tool_msg.content) == ("tool", "add", "5")
    # Tool chatter is not persisted — only the user message and final reply.
    assert len(await db.recent_messages(USER, 10)) == 2


async def test_bad_tool_arguments_are_fed_back_to_model(db: Database) -> None:
    llm = FakeLLM(
        [
            ChatMessage(role="assistant", tool_calls=(ToolCall("add", {"a": 2}),)),
            ChatMessage(role="assistant", tool_calls=(ToolCall("add", {"a": 2, "b": 2}),)),
            ChatMessage(role="assistant", content="4"),
        ]
    )
    assert await make_brain(llm, db).respond(USER, "2+2") == "4"
    first_tool_result = llm.calls[1][0][-1]
    assert first_tool_result.content.startswith("Error: invalid arguments")


async def test_tool_loop_is_capped(db: Database) -> None:
    looping = ChatMessage(role="assistant", tool_calls=(ToolCall("add", {"a": 1, "b": 1}),))
    llm = FakeLLM([looping] * 3)
    reply = await make_brain(llm, db, max_tool_rounds=3).respond(USER, "loop forever")
    assert "gave up" in reply
    assert len(llm.calls) == 3


async def test_offline_llm_raises_and_saves_nothing(db: Database) -> None:
    llm = FakeLLM([], available=False)
    with pytest.raises(LLMUnavailableError):
        await make_brain(llm, db).respond(USER, "hello?")
    assert await db.recent_messages(USER, 10) == []
