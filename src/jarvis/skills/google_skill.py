"""Base class for skills that use the owner's Google account."""

from jarvis.google import GoogleClient
from jarvis.skills.base import Skill, SkillContext


class GoogleSkill(Skill):
    """Hidden from the model until the owner has run the Google login."""

    @classmethod
    def is_enabled(cls, ctx: SkillContext) -> bool:
        return ctx.google is not None

    @property
    def google(self) -> GoogleClient:
        assert self.ctx.google is not None  # guaranteed by is_enabled
        return self.ctx.google
