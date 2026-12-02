"""The contract every skill follows.

A skill is a small class with:
  * `name` / `description` — what the model sees when deciding whether to call it,
  * `Params` — a pydantic model describing its arguments (turned into JSON Schema for the
    model, and used to validate whatever arguments the model actually sends), and
  * `run()` — the async function that does the work and returns text for the model.

Small local models sometimes send wrong or missing arguments, so validating with
pydantic before running anything is important: on failure we send the validation error
back to the model so it can correct itself instead of the skill crashing.
"""

from abc import ABC, abstractmethod
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from jarvis.llm import ToolSpec


class NoParams(BaseModel):
    """Use for skills that take no arguments."""

    model_config = ConfigDict(extra="forbid")


class Skill(ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    Params: ClassVar[type[BaseModel]] = NoParams

    @abstractmethod
    async def run(self, params: Any) -> str:
        """Do the work. `params` is an instance of `self.Params`. Return text for the model."""

    def spec(self) -> ToolSpec:
        schema = self.Params.model_json_schema()
        schema.pop("title", None)  # noise for the model
        return ToolSpec(name=self.name, description=self.description, parameters=schema)
