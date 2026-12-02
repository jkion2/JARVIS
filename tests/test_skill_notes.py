from jarvis.skills import SkillContext
from jarvis.skills.builtin.notes import Forget, ForgetParams, Remember, RememberParams
from tests.conftest import OWNER


async def test_remember_and_forget(ctx: SkillContext) -> None:
    assert await Remember(ctx).run(RememberParams(text="Wifi password is on the fridge.")) == (
        "Saved note #1."
    )
    assert [n.text for n in await ctx.db.list_notes(OWNER)] == ["Wifi password is on the fridge."]

    assert await Forget(ctx).run(ForgetParams(note_id=1)) == "Deleted note #1."
    assert await ctx.db.list_notes(OWNER) == []


async def test_forget_unknown_note(ctx: SkillContext) -> None:
    assert (await Forget(ctx).run(ForgetParams(note_id=42))).startswith("Error")
