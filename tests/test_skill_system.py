import dataclasses

import pytest
from pydantic import ValidationError

from jarvis.alerts import AlertManager
from jarvis.skills import SkillContext, SkillRegistry
from jarvis.skills.builtin.system import MuteAlerts, MuteParams, UnmuteAlerts
from tests.conftest import OWNER

# Frozen clock: Wed 2026-12-02 14:30 EST.


@pytest.fixture
def alert_ctx(ctx: SkillContext) -> SkillContext:
    async def notify(user_id: int, text: str) -> None:
        pass

    return dataclasses.replace(ctx, alerts=AlertManager(ctx.db, ctx.clock, notify, OWNER))


async def test_mute_until_time_rolls_to_tomorrow(alert_ctx: SkillContext) -> None:
    result = await MuteAlerts(alert_ctx).run(MuteParams(until="7am"))
    assert result == "Alerts muted until Thu Dec 03 7:00 AM."
    assert alert_ctx.alerts and await alert_ctx.alerts.muted_until() is not None


async def test_mute_for_minutes(alert_ctx: SkillContext) -> None:
    result = await MuteAlerts(alert_ctx).run(MuteParams(minutes=120))
    assert result == "Alerts muted until Wed Dec 02 4:30 PM."


async def test_unmute(alert_ctx: SkillContext) -> None:
    await MuteAlerts(alert_ctx).run(MuteParams(minutes=60))
    await UnmuteAlerts(alert_ctx).run(UnmuteAlerts.Params())
    assert alert_ctx.alerts and await alert_ctx.alerts.muted_until() is None


def test_mute_needs_exactly_one_option() -> None:
    with pytest.raises(ValidationError):
        MuteParams()
    with pytest.raises(ValidationError):
        MuteParams(until="07:00", minutes=5)


async def test_alert_skills_hidden_without_alert_manager(ctx: SkillContext, alert_ctx) -> None:
    assert "mute_alerts" not in SkillRegistry.discover(ctx).names
    assert "mute_alerts" in SkillRegistry.discover(alert_ctx).names
