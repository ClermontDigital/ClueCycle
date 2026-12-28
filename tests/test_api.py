"""Setup, the WebSocket API, and who can see and change what."""
from datetime import date, timedelta

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.clue_cycle.access import CONF_EXPOSE, CONF_OWNER, CONF_SHARING
from custom_components.clue_cycle.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util


async def _setup(hass: HomeAssistant, owner: str, sharing=None, expose=False) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title="Alex", unique_id=owner,
        data={"name": "Alex", CONF_OWNER: owner},
        options={"goal": "conceive", "cycle_length": 28, "period_length": 5, "luteal_length": 14,
                 CONF_SHARING: sharing or {}, CONF_EXPOSE: expose},
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, "http", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _ws(client, **msg):
    await client.send_json_auto_id(msg)
    return await client.receive_json()


async def test_owner_logs_and_reads(hass, hass_ws_client, hass_admin_user):
    entry = await _setup(hass, hass_admin_user.id)
    client = await hass_ws_client(hass)
    trackers = await _ws(client, type=f"{DOMAIN}/trackers")
    assert trackers["result"] == [{"entry_id": entry.entry_id, "name": "Alex", "role": "owner", "owner": hass_admin_user.id}]

    today = date.today()
    start = today - timedelta(days=3)
    for i in range(3):
        r = await _ws(client, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id,
                      date=(start + timedelta(days=i)).isoformat(), changes={"period": "medium", "mind": ["calm"]})
        assert r["success"], r
    ov = await _ws(client, type=f"{DOMAIN}/overview", entry_id=entry.entry_id, date=today.isoformat())
    assert ov["result"]["prediction"]["cycle_day"] == 4
    assert ov["result"]["tracker"]["role"] == "owner"

    days = await _ws(client, type=f"{DOMAIN}/days", entry_id=entry.entry_id, start=start.isoformat(), end=today.isoformat())
    log = days["result"][start.isoformat()]
    assert log["period"] == "medium" and log["updated_by"] == hass_admin_user.id

    # Clearing a value removes it; an empty day disappears.
    await _ws(client, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date=start.isoformat(),
              changes={"period": None, "mind": []})
    days = await _ws(client, type=f"{DOMAIN}/days", entry_id=entry.entry_id, start=start.isoformat(), end=start.isoformat())
    assert days["result"] == {}


async def test_rejects_bad_values(hass, hass_ws_client, hass_admin_user):
    entry = await _setup(hass, hass_admin_user.id)
    client = await hass_ws_client(hass)
    r = await _ws(client, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date="2026-10-07", changes={"period": "gushing"})
    assert not r["success"] and r["error"]["code"] == "invalid"
    r = await _ws(client, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date="2026-10-07", changes={"tags": ["nope"]})
    assert not r["success"]
    r = await _ws(client, type=f"{DOMAIN}/tag_add", entry_id=entry.entry_id, name="Back pain")
    assert r["result"] == ["Back pain"]
    r = await _ws(client, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date="2026-10-07", changes={"tags": ["back pain"]})
    assert r["result"]["log"]["tags"] == ["Back pain"]


async def test_private_by_default(hass, hass_ws_client, hass_admin_user, hass_read_only_user, hass_read_only_access_token):
    entry = await _setup(hass, hass_admin_user.id)
    other = await hass_ws_client(hass, hass_read_only_access_token)
    assert (await _ws(other, type=f"{DOMAIN}/trackers"))["result"] == []
    r = await _ws(other, type=f"{DOMAIN}/overview", entry_id=entry.entry_id)
    assert not r["success"] and r["error"]["code"] == "not_found"


async def test_shared_view_cannot_edit_or_reshare(hass, hass_ws_client, hass_admin_user, hass_read_only_user,
                                                  hass_read_only_access_token):
    entry = await _setup(hass, hass_admin_user.id, sharing={hass_read_only_user.id: "view"})
    other = await hass_ws_client(hass, hass_read_only_access_token)
    assert (await _ws(other, type=f"{DOMAIN}/trackers"))["result"][0]["role"] == "view"
    assert (await _ws(other, type=f"{DOMAIN}/overview", entry_id=entry.entry_id))["success"]
    r = await _ws(other, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date="2026-10-07", changes={"period": "light"})
    assert r["error"]["code"] == "unauthorized"
    r = await _ws(other, type=f"{DOMAIN}/sharing_set", entry_id=entry.entry_id, sharing={})
    assert r["error"]["code"] == "unauthorized"


async def test_owner_shares_for_editing_then_revokes(hass, hass_ws_client, hass_admin_user, hass_read_only_user,
                                                     hass_read_only_access_token):
    entry = await _setup(hass, hass_admin_user.id)
    owner = await hass_ws_client(hass)
    other = await hass_ws_client(hass, hass_read_only_access_token)
    r = await _ws(owner, type=f"{DOMAIN}/sharing", entry_id=entry.entry_id)
    assert hass_read_only_user.id in [u["id"] for u in r["result"]["users"]]
    await _ws(owner, type=f"{DOMAIN}/sharing_set", entry_id=entry.entry_id, sharing={hass_read_only_user.id: "edit"})
    r = await _ws(other, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date="2026-10-07", changes={"period": "light"})
    assert r["success"] and r["result"]["log"]["updated_by"] == hass_read_only_user.id
    await _ws(owner, type=f"{DOMAIN}/sharing_set", entry_id=entry.entry_id, sharing={})
    assert (await _ws(other, type=f"{DOMAIN}/trackers"))["result"] == []


async def test_live_updates_reach_other_viewers(hass, hass_ws_client, hass_admin_user, hass_read_only_user,
                                                hass_read_only_access_token):
    entry = await _setup(hass, hass_admin_user.id, sharing={hass_read_only_user.id: "view"})
    owner = await hass_ws_client(hass)
    other = await hass_ws_client(hass, hass_read_only_access_token)
    sub = await _ws(other, type=f"{DOMAIN}/subscribe", entry_id=entry.entry_id)
    assert sub["success"]
    await _ws(owner, type=f"{DOMAIN}/set_day", entry_id=entry.entry_id, date="2026-10-07", changes={"period": "light"})
    event = await other.receive_json()
    assert event["type"] == "event" and event["event"] == {"changed": True}


async def test_import_dry_run_then_real(hass, hass_ws_client, hass_admin_user):
    import base64, json
    entry = await _setup(hass, hass_admin_user.id)
    client = await hass_ws_client(hass)
    raw = json.dumps({"data": [{"day": "2026-09-13", "period": "heavy", "tags": ["TIRED"]},
                               {"day": "2026-09-14", "period": "medium"}]})
    content = base64.b64encode(raw.encode()).decode()
    r = await _ws(client, type=f"{DOMAIN}/import", entry_id=entry.entry_id, content=content, dry_run=True)
    assert r["result"]["days"] == 2 and r["result"]["dry_run"]
    days = await _ws(client, type=f"{DOMAIN}/days", entry_id=entry.entry_id, start="2026-09-01", end="2026-09-30")
    assert days["result"] == {}
    r = await _ws(client, type=f"{DOMAIN}/import", entry_id=entry.entry_id, content=content)
    assert r["result"]["new_days"] == 2
    ov = await _ws(client, type=f"{DOMAIN}/overview", entry_id=entry.entry_id, date="2026-09-20")
    assert ov["result"]["tags"] == ["TIRED"] and ov["result"]["prediction"]["cycle_day"] == 8


async def test_import_asks_for_the_zip_password(hass, hass_ws_client, hass_admin_user):
    import base64
    from .test_importer import PROTECTED_ZIP
    entry = await _setup(hass, hass_admin_user.id)
    client = await hass_ws_client(hass)
    content = base64.b64encode(PROTECTED_ZIP).decode()
    r = await _ws(client, type=f"{DOMAIN}/import", entry_id=entry.entry_id, content=content, dry_run=True)
    assert not r["success"] and r["error"]["code"] == "password_required"
    r = await _ws(client, type=f"{DOMAIN}/import", entry_id=entry.entry_id, content=content, password="testpass")
    assert r["success"] and r["result"]["new_days"] == 2


async def test_sensors_only_when_owner_turns_them_on(hass, hass_admin_user):
    await _setup(hass, hass_admin_user.id)
    assert not [s for s in hass.states.async_entity_ids() if "alex" in s]


async def test_sensors_when_exposed(hass, hass_admin_user):
    await _setup(hass, hass_admin_user.id, expose=True)
    ids = hass.states.async_entity_ids()
    assert "sensor.alex_cycle_cycle_day" in ids
    assert "binary_sensor.alex_cycle_on_period" in ids
    assert "calendar.alex_cycle_cycle" in ids


async def test_config_flow_creates_private_tracker(hass, hass_admin_user):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {
        "name": "Alex", "owner": hass_admin_user.id, "goal": "conceive", "cycle_length": 32, "period_length": 6})
    assert result["type"] == "create_entry"
    assert result["data"][CONF_OWNER] == hass_admin_user.id
    assert result["options"][CONF_SHARING] == {}


async def test_track_layout_is_shared_and_needs_edit(hass, hass_ws_client, hass_admin_user, hass_read_only_user,
                                                     hass_read_only_access_token):
    entry = await _setup(hass, hass_admin_user.id, sharing={hass_read_only_user.id: "view"})
    client = await hass_ws_client(hass)
    r = await _ws(client, type=f"{DOMAIN}/layout_set", entry_id=entry.entry_id,
                  order=["period", "pain", "sex", "nonsense", "pain"], hidden=["party", "period", "nonsense"])
    assert r["result"] == {"order": ["period", "pain", "sex"], "hidden": ["party"]}
    ov = await _ws(client, type=f"{DOMAIN}/overview", entry_id=entry.entry_id)
    assert ov["result"]["layout"]["hidden"] == ["party"]
    viewer = await hass_ws_client(hass, hass_read_only_access_token)
    r = await _ws(viewer, type=f"{DOMAIN}/layout_set", entry_id=entry.entry_id, order=["pain"])
    assert r["error"]["code"] == "unauthorized"


async def test_the_resource_list_is_loaded_once(hass, hass_ws_client, hass_admin_user):
    """Registering the card marks the resource list loaded, so the dashboards' own request doesn't load it again."""
    from homeassistant.components.lovelace import LOVELACE_DATA

    assert await async_setup_component(hass, "lovelace", {})
    resources = hass.data[LOVELACE_DATA].resources
    loads, load = [], resources.async_load

    async def counted():
        loads.append(1)
        await load()

    resources.async_load = counted
    await _setup(hass, hass_admin_user.id)
    client = await hass_ws_client(hass)
    r = await _ws(client, type="lovelace/resources")
    assert [i["url"] for i in r["result"] if i["url"].startswith("/clue_cycle/")] != []
    assert len(loads) == 1


async def test_turning_sensors_off_removes_them_and_their_history(recorder_mock, hass, hass_ws_client, hass_admin_user):
    """Entities are listed to every user and their states are kept, so switching off leaves nothing behind."""
    from homeassistant.components.recorder import get_instance, history
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from pytest_homeassistant.components.recorder.common import async_wait_recording_done

    entry = await _setup(hass, hass_admin_user.id, expose=True)
    ent_reg, dev_reg = er.async_get(hass), dr.async_get(hass)
    ids = [e.entity_id for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)]
    assert len(ids) == 13 and "sensor.alex_cycle_next_period" in ids
    assert dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    hass.states.async_set("sensor.unrelated", "1")
    await async_wait_recording_done(hass)

    def _recorded() -> dict:
        return history.get_significant_states(hass, dt_util.utcnow() - timedelta(days=1), None, ids + ["sensor.unrelated"])

    before = await get_instance(hass).async_add_executor_job(_recorded)
    assert set(ids) <= set(before)

    client = await hass_ws_client(hass)
    r = await _ws(client, type=f"{DOMAIN}/sharing_set", entry_id=entry.entry_id, expose_entities=False)
    assert r["success"] and r["result"]["expose_entities"] is False
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    assert er.async_entries_for_config_entry(ent_reg, entry.entry_id) == []
    assert dr.async_entries_for_config_entry(dev_reg, entry.entry_id) == []
    assert not [s for s in hass.states.async_entity_ids() if "alex" in s]
    after = await get_instance(hass).async_add_executor_job(_recorded)
    assert list(after) == ["sensor.unrelated"]   # only the tracker's own history went
    assert entry.state.name == "LOADED"          # the tracker itself carries on


async def test_leftovers_of_a_tracker_already_switched_off_are_removed_at_setup(hass, hass_admin_user):
    """A tracker whose sensors were turned off before 0.5.4 still has them listed, as unavailable."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from pytest_homeassistant.common import async_mock_service

    entry = MockConfigEntry(
        domain=DOMAIN, title="Alex", unique_id=hass_admin_user.id, data={"name": "Alex", CONF_OWNER: hass_admin_user.id},
        options={"goal": "track", CONF_SHARING: {}, CONF_EXPOSE: False})
    entry.add_to_hass(hass)
    ent_reg, dev_reg = er.async_get(hass), dr.async_get(hass)
    device = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.entry_id)}, name="Alex cycle")
    for domain, key in (("sensor", "next_period"), ("binary_sensor", "on_period"), ("calendar", "calendar")):
        ent_reg.async_get_or_create(domain, DOMAIN, f"{entry.entry_id}_{key}", config_entry=entry, device_id=device.id,
                                    suggested_object_id=f"alex_cycle_{key}")
    other = ent_reg.async_get_or_create("sensor", "other", "kept")
    purges = async_mock_service(hass, "recorder", "purge_entities")

    assert await async_setup_component(hass, "http", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert er.async_entries_for_config_entry(ent_reg, entry.entry_id) == []
    assert dev_reg.async_get(device.id) is None
    assert ent_reg.async_get(other.entity_id)
    assert len(purges) == 1 and purges[0].data["keep_days"] == 0
    assert sorted(purges[0].data["entity_id"]) == [
        "binary_sensor.alex_cycle_on_period", "calendar.alex_cycle_calendar", "sensor.alex_cycle_next_period"]
    # Nothing left: the next start has nothing to do.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(purges) == 1


async def test_sensors_off_without_a_recorder_still_cleans_up(hass, hass_ws_client, hass_admin_user):
    from homeassistant.helpers import entity_registry as er

    entry = await _setup(hass, hass_admin_user.id, expose=True)
    client = await hass_ws_client(hass)
    await _ws(client, type=f"{DOMAIN}/sharing_set", entry_id=entry.entry_id, expose_entities=False)
    await hass.async_block_till_done()
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []
    assert entry.state.name == "LOADED"
