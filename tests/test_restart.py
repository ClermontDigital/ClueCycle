"""Reminders over a restart: missed doses, the day's phase check, and snoozes and follow-ups still to go out."""
from datetime import datetime, timedelta

from pytest_homeassistant.common import async_fire_time_changed

from custom_components.clue_cycle.const import DOMAIN
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, CoreState
from homeassistant.util import dt as dt_util

from .test_api import _setup, _ws
from .test_treatment_api import _fake_phone


def _at(hhmm: str, day: int = 29) -> datetime:
    """A time on a day in December 2026, on Home Assistant's own clock."""
    hour, minute = map(int, hhmm.split(":"))
    return datetime(2026, 12, day, hour, minute, tzinfo=dt_util.get_default_time_zone())


async def _tracker_with_a_reminder(hass, client, user, **reminder):
    entry = await _setup(hass, user.id)
    calls = _fake_phone(hass, user.id)
    r = await _ws(client, type=f"{DOMAIN}/schedule_set", entry_id=entry.entry_id, med="gonal_f", dose=150, unit="IU",
                  time="19:00", start="2026-01-01", targets=["mobile_app_test_phone"], **reminder)
    assert r["success"], r
    return entry, calls, r["result"]["id"]


async def _restart(hass, entry, freezer, when: datetime) -> None:
    """Home Assistant stops, and comes back at `when`: timers are gone, only the storage is left."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.move_to(when)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _tick(hass, freezer, when: datetime) -> None:
    freezer.move_to(when)
    async_fire_time_changed(hass, when)
    await hass.async_block_till_done()


def _store(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]["store"]


async def test_a_dose_that_came_due_while_down_is_sent_at_start(hass, hass_ws_client, hass_admin_user, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("18:00"))
    entry, calls, _ = await _tracker_with_a_reminder(hass, client, hass_admin_user)
    await _restart(hass, entry, freezer, _at("19:10"))
    assert len(calls) == 1 and calls[0].data["title"] == "Gonal-f 150 IU"
    assert calls[0].data["message"] == "dose due at 19:00"
    assert "—" not in calls[0].data["title"] + calls[0].data["message"]
    # A second restart (or a reload) inside the half hour doesn't send it again...
    await _restart(hass, entry, freezer, _at("19:15"))
    assert len(calls) == 1
    # ...and the follow-up booked by the catch-up, half an hour after it, still comes.
    await _tick(hass, freezer, _at("19:39"))
    assert len(calls) == 1
    await _tick(hass, freezer, _at("19:41"))
    assert len(calls) == 2 and calls[1].data["message"] == "Still to do: dose due at 19:00"
    assert _store(hass, entry).pending == []


async def test_a_dose_just_before_midnight_is_caught_up_on_the_next_day(hass, hass_ws_client, hass_admin_user, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("18:00", day=28))
    entry = await _setup(hass, hass_admin_user.id)
    calls = _fake_phone(hass, hass_admin_user.id)
    await _ws(client, type=f"{DOMAIN}/schedule_set", entry_id=entry.entry_id, med="gonal_f", time="23:50",
              start="2026-01-01", targets=["mobile_app_test_phone"])
    await _restart(hass, entry, freezer, _at("00:10", day=29))
    assert len(calls) == 1
    assert calls[0].data["data"]["actions"][0]["action"].endswith("_20261228")   # Done logs it on the 28th


async def test_nothing_is_caught_up_when_it_should_not_be(hass, hass_ws_client, hass_admin_user, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("18:00"))
    entry, calls, sid = await _tracker_with_a_reminder(hass, client, hass_admin_user)
    # Not due yet, and due more than half an hour ago.
    await _restart(hass, entry, freezer, _at("18:59"))
    await _restart(hass, entry, freezer, _at("19:31"))
    assert calls == []
    # Already logged.
    await _store(hass, entry).async_add_dose("2026-12-30", {"med": "gonal_f", "dose": 150}, hass_admin_user.id)
    await _restart(hass, entry, freezer, _at("19:05", day=30))
    assert calls == []
    # Switched off.
    store = _store(hass, entry)
    await store.async_set_schedule({**store.schedules[0], "enabled": False}, {"mobile_app_test_phone"}, hass_admin_user.id)
    await _restart(hass, entry, freezer, _at("19:05", day=31))
    assert calls == []


async def test_the_clock_and_the_catch_up_do_not_both_send(hass, hass_ws_client, hass_admin_user, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("18:00"))
    entry, calls, sid = await _tracker_with_a_reminder(hass, client, hass_admin_user, follow_up=False)
    await _restart(hass, entry, freezer, _at("19:00"))
    assert len(calls) == 1
    await hass.data[DOMAIN][entry.entry_id]["reminders"]._due(sid, dt_util.now())
    assert len(calls) == 1
    # The next day's goes out as usual.
    freezer.move_to(_at("19:00", day=30))
    await hass.data[DOMAIN][entry.entry_id]["reminders"]._due(sid, dt_util.now())
    assert len(calls) == 2


async def test_catch_up_waits_until_home_assistant_has_started(hass, hass_ws_client, hass_admin_user, freezer):
    """During start-up the phones' notify services may not be there yet."""
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("18:00"))
    entry, calls, _ = await _tracker_with_a_reminder(hass, client, hass_admin_user)
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.move_to(_at("19:10"))
    hass.set_state(CoreState.starting)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert calls == []
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert len(calls) == 1


async def test_a_follow_up_survives_a_restart(hass, hass_ws_client, hass_admin_user, hass_storage, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("19:00"))
    entry, calls, sid = await _tracker_with_a_reminder(hass, client, hass_admin_user)
    await hass.data[DOMAIN][entry.entry_id]["reminders"]._due(sid, dt_util.now())
    await hass.async_block_till_done()
    assert len(calls) == 1
    saved = hass_storage[f"clue_cycle.{entry.entry_id}"]["data"]["pending"]
    assert [(p["schedule"], p["day"], p["only_if_not_logged"]) for p in saved] == [(sid, "2026-12-29", True)]
    await _restart(hass, entry, freezer, _at("19:10"))
    assert len(calls) == 1                                  # the first one isn't repeated
    await _tick(hass, freezer, _at("19:29"))
    assert len(calls) == 1
    await _tick(hass, freezer, _at("19:31"))
    assert len(calls) == 2 and calls[1].data["message"].startswith("Still to do")
    assert hass_storage[f"clue_cycle.{entry.entry_id}"]["data"]["pending"] == []


async def test_a_follow_up_is_dropped_when_the_dose_was_logged(hass, hass_ws_client, hass_admin_user, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("19:00"))
    entry, calls, sid = await _tracker_with_a_reminder(hass, client, hass_admin_user)
    await hass.data[DOMAIN][entry.entry_id]["reminders"]._due(sid, dt_util.now())
    await _ws(client, type=f"{DOMAIN}/dose_add", entry_id=entry.entry_id, date="2026-12-29", med="gonal_f", dose=150)
    await _restart(hass, entry, freezer, _at("19:45"))      # down over the follow-up's time
    await _tick(hass, freezer, _at("19:46"))
    assert len(calls) == 1
    assert _store(hass, entry).pending == []


async def test_a_snooze_survives_a_restart(hass, hass_ws_client, hass_admin_user, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("19:00"))
    entry, calls, sid = await _tracker_with_a_reminder(hass, client, hass_admin_user, follow_up=False)
    await hass.data[DOMAIN][entry.entry_id]["reminders"]._due(sid, dt_util.now())
    snooze = calls[0].data["data"]["actions"][1]["action"]
    freezer.move_to(_at("19:05"))
    hass.bus.async_fire("mobile_app_notification_action", {"action": snooze})
    await hass.async_block_till_done()
    assert len(_store(hass, entry).pending) == 1
    await _restart(hass, entry, freezer, _at("19:10"))
    await _tick(hass, freezer, _at("19:19"))
    assert len(calls) == 1
    await _tick(hass, freezer, _at("19:21"))                # 15 minutes after the snooze, not after the restart
    assert len(calls) == 2 and calls[1].data["message"] == "Still to do: dose due at 19:00"
    assert _store(hass, entry).pending == []


async def test_a_snooze_that_came_due_while_down_goes_out_at_start_unless_stale(hass, hass_ws_client, hass_admin_user,
                                                                                 freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("19:00"))
    entry, calls, sid = await _tracker_with_a_reminder(hass, client, hass_admin_user, follow_up=False)
    reminders = hass.data[DOMAIN][entry.entry_id]["reminders"]
    await reminders._due(sid, dt_util.now())
    snooze = calls[0].data["data"]["actions"][1]["action"]
    hass.bus.async_fire("mobile_app_notification_action", {"action": snooze})
    await hass.async_block_till_done()
    await _restart(hass, entry, freezer, _at("21:00"))
    await _tick(hass, freezer, _at("21:00") + timedelta(seconds=1))
    assert len(calls) == 2
    # Snoozed again, then down for more than half a day: too late to be any use.
    hass.bus.async_fire("mobile_app_notification_action", {"action": snooze})
    await hass.async_block_till_done()
    assert len(_store(hass, entry).pending) == 1
    await _restart(hass, entry, freezer, _at("10:00", day=30))
    await _tick(hass, freezer, _at("10:01", day=30))
    assert len(calls) == 2
    assert _store(hass, entry).pending == []


async def test_done_and_removing_the_reminder_clear_what_was_waiting(hass, hass_ws_client, hass_admin_user, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("19:00"))
    entry, calls, sid = await _tracker_with_a_reminder(hass, client, hass_admin_user)
    reminders = hass.data[DOMAIN][entry.entry_id]["reminders"]
    await reminders._due(sid, dt_util.now())
    assert len(_store(hass, entry).pending) == 1
    done = calls[0].data["data"]["actions"][0]["action"]
    hass.bus.async_fire("mobile_app_notification_action", {"action": done}, context=Context(user_id=hass_admin_user.id))
    await hass.async_block_till_done()
    assert _store(hass, entry).pending == []
    await _restart(hass, entry, freezer, _at("19:10"))
    await _tick(hass, freezer, _at("19:40"))
    assert [c.data["message"] for c in calls] == ["dose due at 19:00", "clear_notification"]

    # A reminder that is removed takes its waiting follow-up with it.
    freezer.move_to(_at("19:00", day=30))
    await hass.data[DOMAIN][entry.entry_id]["reminders"]._due(sid, dt_util.now())
    assert len(_store(hass, entry).pending) == 1
    await _store(hass, entry).async_remove_schedule(sid)
    assert _store(hass, entry).pending == [] and _store(hass, entry).sent == {}


async def test_the_days_phase_check_runs_at_start_if_it_was_missed(hass, hass_ws_client, hass_admin_user, freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    freezer.move_to(_at("07:00", day=28))
    entry = await _setup(hass, hass_admin_user.id)
    calls = _fake_phone(hass, hass_admin_user.id)
    for day in ("2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"):
        await _ws(client, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date=day, changes={"period": "medium"})
    r = await _ws(client, type=f"{DOMAIN}/settings_set", entry_id=entry.entry_id,
                  phase_notify={"enabled": True, "time": "08:00", "targets": ["mobile_app_test_phone"]})
    assert r["success"]
    store = _store(hass, entry)
    assert store.notified["checked"] == "2026-12-28"         # seeded on switching on
    # The phase last notified was a different one, and Home Assistant is down over 08:00 the next day.
    await store.async_set_notified("follicular", "2026-12-20")
    store.notified["checked"] = "2026-12-28"
    await store.async_save()

    await _restart(hass, entry, freezer, _at("07:30"))       # back before 08:00: the clock will do it
    assert calls == []
    await _restart(hass, entry, freezer, _at("09:00"))       # back after 08:00: caught up
    _, status = hass.data[DOMAIN][entry.entry_id]["reminders"].current_phase(dt_util.now().date())
    assert len(calls) == 1 and calls[0].data["title"] == status["headline"]
    assert "—" not in calls[0].data["title"] + calls[0].data["message"]
    assert _store(hass, entry).notified["checked"] == "2026-12-29"
    await _restart(hass, entry, freezer, _at("09:30"))       # and only once
    assert len(calls) == 1

    # A day on which the phase hasn't changed is still marked as checked, so a restart has nothing to do.
    freezer.move_to(_at("08:00", day=30))
    reminders = hass.data[DOMAIN][entry.entry_id]["reminders"]
    phase, _ = reminders.current_phase(dt_util.now().date())
    await _store(hass, entry).async_set_notified(phase, "2026-12-29")
    await reminders._phase_check(dt_util.now())
    assert _store(hass, entry).notified == {"phase": phase, "date": "2026-12-29", "checked": "2026-12-30"}
    await _restart(hass, entry, freezer, _at("09:00", day=30))
    assert len(calls) == 1


async def test_a_reminders_first_day_defaults_to_today_on_home_assistants_clock(hass, hass_ws_client, hass_admin_user,
                                                                                freezer):
    client = await hass_ws_client(hass)   # signed in before the clock moves; only used before a restart
    await hass.config.async_set_time_zone("Australia/Brisbane")
    freezer.move_to("2026-12-28 20:00:00+00:00")             # already the 29th in Brisbane
    entry = await _setup(hass, hass_admin_user.id)
    _fake_phone(hass, hass_admin_user.id)
    r = await _ws(client, type=f"{DOMAIN}/schedule_set", entry_id=entry.entry_id, med="gonal_f", time="19:00",
                  targets=["mobile_app_test_phone"])
    assert r["result"]["start"] == "2026-12-29"
