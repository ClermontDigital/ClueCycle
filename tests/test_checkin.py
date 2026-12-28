"""The daily check-in, "the owner's phones" as a recipient, and the admin notification switches."""
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.clue_cycle.const import DOMAIN
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util

from .test_api import _setup, _ws


def _phone(hass: HomeAssistant, user_id: str, name: str, os_name: str = "iOS") -> list[ServiceCall]:
    MockConfigEntry(domain="mobile_app", title=name,
                    data={"user_id": user_id, "device_name": name, "os_name": os_name}).add_to_hass(hass)
    calls: list[ServiceCall] = []

    async def _record(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("notify", f"mobile_app_{name.lower().replace(' ', '_')}", _record)
    return calls


async def test_checkin_goes_to_the_owners_phones_and_opens_track(hass, hass_ws_client, hass_admin_user):
    entry = await _setup(hass, hass_admin_user.id)
    phone = _phone(hass, hass_admin_user.id, "Owner phone")
    mac = _phone(hass, hass_admin_user.id, "Owner mac", os_name="macOS")
    client = await hass_ws_client(hass)
    r = await _ws(client, type=f"{DOMAIN}/checkin_set", entry_id=entry.entry_id, enabled=True, time="12:00",
                  targets=["owner"], open_path="/dashboard-cycle/cycle")
    assert r["success"] and r["result"]["targets"] == ["owner"]
    reminders = hass.data[DOMAIN][entry.entry_id]["reminders"]
    await reminders._checkin_due(dt_util.now().replace(hour=12, minute=0))
    assert len(phone) == 1 and not mac                       # phones, not Macs
    sent = phone[0].data
    assert sent["message"] == "How do you feel today?"
    assert sent["data"]["url"] == "/dashboard-cycle/cycle?cc_view=track" == sent["data"]["clickAction"]
    # A phone signed in after the reminder was set up is included too.
    later = _phone(hass, hass_admin_user.id, "New phone")
    await reminders._checkin_due(dt_util.now().replace(hour=12, minute=0))
    assert len(later) == 1


async def test_checkin_is_skipped_once_something_is_logged(hass, hass_ws_client, hass_admin_user):
    entry = await _setup(hass, hass_admin_user.id)
    phone = _phone(hass, hass_admin_user.id, "Owner phone")
    client = await hass_ws_client(hass)
    await _ws(client, type=f"{DOMAIN}/checkin_set", entry_id=entry.entry_id, enabled=True, targets=["owner"])
    await _ws(client, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date=dt_util.now().date().isoformat(),
              changes={"feelings": ["happy"]})
    await hass.data[DOMAIN][entry.entry_id]["reminders"]._checkin_due(dt_util.now())
    assert phone == []


async def test_editors_can_set_it_viewers_cannot(hass, hass_ws_client, hass_admin_user, hass_read_only_user,
                                                 hass_read_only_access_token):
    entry = await _setup(hass, hass_admin_user.id, sharing={hass_read_only_user.id: "view"})
    viewer = await hass_ws_client(hass, hass_read_only_access_token)
    r = await _ws(viewer, type=f"{DOMAIN}/checkin_set", entry_id=entry.entry_id, enabled=True, targets=["owner"])
    assert r["error"]["code"] == "unauthorized"
    owner = await hass_ws_client(hass)
    r = await _ws(owner, type=f"{DOMAIN}/checkin_set", entry_id=entry.entry_id, enabled=True, targets=["mobile_app_strangers_phone"])
    assert not r["success"]


async def test_admin_can_switch_on_the_owners_notifications(hass, hass_admin_user):
    """For a tracker the admin can't see: notifications only ever go to the owner's own phones."""
    entry = await _setup(hass, "someone-else")
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        "notify_phase": True, "notify_phase_time": "08:00:00", "notify_checkin": True, "notify_checkin_time": "12:00:00",
        "open_path": "/lovelace/cycle"})
    assert r["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["phase_notify"]["enabled"] and entry.options["phase_notify"]["targets"] == ["owner"]
    store = hass.data[DOMAIN][entry.entry_id]["store"]
    assert store.checkin["enabled"] and store.checkin["targets"] == ["owner"] and store.checkin["open_path"] == "/lovelace/cycle"
    assert store.notified.get("phase")   # seeded, so switching on doesn't announce the current phase


async def test_admin_form_neither_shows_nor_changes_the_owners_cycle_settings(hass, hass_ws_client, hass_admin_user):
    """The owner's goal and lengths are health data: the admin form has no such fields, and saving it keeps them."""
    entry = await _setup(hass, "someone-else", sharing={"a-partner": "edit"})
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "goal": "track", "cycle_length": 33, "period_length": 7, "luteal_length": 11,
        "treatment_tracking": True})
    await hass.async_block_till_done()
    before = dict(entry.options)

    r = await hass.config_entries.options.async_init(entry.entry_id)
    fields = {str(key): key for key in r["data_schema"].schema}
    assert set(fields) == {"notify_phase", "notify_phase_time", "notify_checkin", "notify_checkin_time", "open_path"}
    shown = str([(str(k), k.default() if callable(getattr(k, "default", None)) else None, k.description)
                 for k in fields.values()])
    for private in ("track", "33", "11"):
        assert private not in shown

    # The old form's fields are refused, not quietly accepted.
    with pytest.raises(Exception):  # noqa: B017, PT011 - a schema error, whichever class this HA raises
        await hass.config_entries.options.async_configure(r["flow_id"], {
            "goal": "conceive", "cycle_length": 28, "period_length": 5, "luteal_length": 14,
            "notify_phase": False, "notify_phase_time": "08:00:00", "notify_checkin": False,
            "notify_checkin_time": "12:00:00"})

    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        "notify_phase": True, "notify_phase_time": "07:30:00", "notify_checkin": False, "notify_checkin_time": "12:00:00"})
    assert r["type"] == "create_entry"
    await hass.async_block_till_done()
    after = dict(entry.options)
    assert after.pop("phase_notify") == {"enabled": True, "time": "07:30", "targets": ["owner"], "discreet": False}
    assert after == before   # goal, lengths, sharing, treatment tracking: all as the owner left them
    assert after["goal"] == "track" and after["cycle_length"] == 33 and after["luteal_length"] == 11
