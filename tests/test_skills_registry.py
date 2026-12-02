import pytest

from jarvis.llm import ToolCall
from jarvis.skills import SkillRegistry
from tests.conftest import AddSkill, BrokenSkill


async def test_valid_call_runs_skill() -> None:
    registry = SkillRegistry([AddSkill()])
    assert await registry.execute(ToolCall("add", {"a": 2, "b": 3})) == "5"


async def test_unknown_tool_returns_error_text() -> None:
    result = await SkillRegistry([AddSkill()]).execute(ToolCall("nope", {}))
    assert result.startswith("Error: unknown tool") and "add" in result


async def test_invalid_arguments_return_error_text_instead_of_raising() -> None:
    result = await SkillRegistry([AddSkill()]).execute(ToolCall("add", {"a": "two"}))
    assert result.startswith("Error: invalid arguments for add")


async def test_crashing_skill_is_contained() -> None:
    result = await SkillRegistry([BrokenSkill()]).execute(ToolCall("broken", {}))
    assert result == "Error: broken failed: boom"


def test_duplicate_names_rejected() -> None:
    with pytest.raises(ValueError):
        SkillRegistry([AddSkill(), AddSkill()])


def test_spec_exposes_json_schema() -> None:
    (spec,) = SkillRegistry([AddSkill()]).specs()
    assert spec.name == "add"
    assert spec.parameters["required"] == ["a", "b"]
    assert spec.parameters["properties"]["a"]["type"] == "integer"


def test_discover_builtin_package_loads() -> None:
    # Phase 1 has no built-in skills yet; this just proves discovery doesn't crash.
    assert isinstance(SkillRegistry.discover().names, list)
