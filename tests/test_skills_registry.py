import pytest

from jarvis.llm import ToolCall
from jarvis.skills import SkillContext, SkillRegistry
from tests.conftest import AddSkill, BrokenSkill


async def test_valid_call_runs_skill(ctx: SkillContext) -> None:
    registry = SkillRegistry([AddSkill(ctx)])
    assert await registry.execute(ToolCall("add", {"a": 2, "b": 3})) == "5"


async def test_unknown_tool_returns_error_text(ctx: SkillContext) -> None:
    result = await SkillRegistry([AddSkill(ctx)]).execute(ToolCall("nope", {}))
    assert result.startswith("Error: unknown tool") and "add" in result


async def test_invalid_arguments_return_error_text_instead_of_raising(ctx: SkillContext) -> None:
    result = await SkillRegistry([AddSkill(ctx)]).execute(ToolCall("add", {"a": "two"}))
    assert result.startswith("Error: invalid arguments for add")


async def test_crashing_skill_is_contained(ctx: SkillContext) -> None:
    result = await SkillRegistry([BrokenSkill(ctx)]).execute(ToolCall("broken", {}))
    assert result == "Error: broken failed: boom"


async def test_duplicate_names_rejected(ctx: SkillContext) -> None:
    with pytest.raises(ValueError):
        SkillRegistry([AddSkill(ctx), AddSkill(ctx)])


async def test_spec_exposes_json_schema(ctx: SkillContext) -> None:
    (spec,) = SkillRegistry([AddSkill(ctx)]).specs()
    assert spec.name == "add"
    assert spec.parameters["required"] == ["a", "b"]
    assert spec.parameters["properties"]["a"]["type"] == "integer"


async def test_discover_finds_builtin_skills(ctx: SkillContext) -> None:
    names = SkillRegistry.discover(ctx).names
    assert {"get_weather", "set_reminder", "list_reminders", "cancel_reminder"} <= set(names)
    assert {"remember", "forget"} <= set(names)
