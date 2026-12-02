"""Finds skills and runs tool calls safely."""

import importlib
import inspect
import logging
import pkgutil

from pydantic import ValidationError

from jarvis.llm import ToolCall, ToolSpec
from jarvis.skills.base import Skill, SkillContext

log = logging.getLogger(__name__)


class SkillRegistry:
    def __init__(self, skills: list[Skill] | None = None) -> None:
        self._skills: dict[str, Skill] = {}
        for skill in skills or []:
            self.register(skill)

    def register(self, skill: Skill) -> None:
        if skill.name in self._skills:
            raise ValueError(f"Duplicate skill name: {skill.name!r}")
        self._skills[skill.name] = skill

    @classmethod
    def discover(cls, ctx: SkillContext, package: str = "jarvis.skills.builtin") -> "SkillRegistry":
        """Import every module in `package` and register each concrete, enabled Skill.

        Adding a skill = dropping a new file into src/jarvis/skills/builtin/. No wiring needed.
        """
        registry = cls()
        pkg = importlib.import_module(package)
        for info in pkgutil.iter_modules(pkg.__path__):
            module = importlib.import_module(f"{package}.{info.name}")
            for _, obj in inspect.getmembers(module, inspect.isclass):
                if (
                    issubclass(obj, Skill)
                    and not inspect.isabstract(obj)
                    and obj.__module__ == module.__name__
                ):
                    if obj.is_enabled(ctx):
                        registry.register(obj(ctx))
                    else:
                        log.info("Skill %s is disabled (not configured)", obj.name)
        log.info("Loaded skills: %s", ", ".join(registry.names) or "(none)")
        return registry

    @property
    def names(self) -> list[str]:
        return sorted(self._skills)

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def specs(self) -> list[ToolSpec]:
        return [s.spec() for s in self._skills.values()]

    async def execute(self, call: ToolCall) -> str:
        """Run a tool call. Never raises: errors are returned as text so the model can react."""
        skill = self._skills.get(call.name)
        if skill is None:
            return f"Error: unknown tool {call.name!r}. Available tools: {', '.join(self.names)}."
        try:
            params = skill.Params.model_validate(call.arguments)
        except ValidationError as exc:
            return f"Error: invalid arguments for {call.name}: {exc.errors(include_url=False)}"
        try:
            return await skill.run(params)
        except Exception as exc:  # a buggy skill must not take the whole bot down
            log.exception("Skill %s failed", call.name)
            return f"Error: {call.name} failed: {exc}"
