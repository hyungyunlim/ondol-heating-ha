from datetime import timedelta
import threading
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)

from custom_components.ondol import logbook as ondol_logbook, model
from custom_components.ondol.const import DOMAIN, EVENT_ONDOL
from custom_components.ondol.coordinator import OndolCoordinator

NEST = "climate.agibang"
OPTIONS = {
    "presence_entity": "binary_sensor.away",
    "daycare_entity": "binary_sensor.daycare",
    "outdoor_entity": "sensor.outdoor",
    "tolerance": 0.5,
    "won_per_hour": 1000,
}
ROOM = {
    "climate_entity": NEST,
    "name": "아기방",
    "comfort": 25.0,
    "sleep": 26.0,
    "eco": 22.0,
    "away": 20.0,
    "follows_daycare": True,
    "schedule": "매일 07:00 편안, 22:30 수면",
}


def set_nest(hass: HomeAssistant, temperature=25.0, current=25.0, action="idle", mode="heat", preset="none"):
    hass.states.async_set(
        NEST,
        mode,
        {
            "temperature": temperature,
            "current_temperature": current,
            "current_humidity": 55,
            "hvac_action": action,
            "preset_mode": preset,
        },
    )


@pytest.fixture
async def entry(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> MockConfigEntry:
    await hass.config.async_set_time_zone("Asia/Seoul")
    freezer.move_to("2026-10-26 12:00:00+09:00")  # a Monday
    set_nest(hass)
    hass.states.async_set("sensor.outdoor", "10.0")
    hass.states.async_set("binary_sensor.away", "off")
    hass.states.async_set("binary_sensor.daycare", "off")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="온돌 난방",
        options=OPTIONS,
        unique_id=DOMAIN,
        subentries_data=[{"data": ROOM, "subentry_type": "room", "title": "아기방", "unique_id": NEST}],
    )
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    return entry


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    with patch.object(OndolCoordinator, "async_calibrate"):  # no recorder in these tests
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


@pytest.fixture
def calls(hass: HomeAssistant, entry: MockConfigEntry):
    """Nest commands (registered after setup, so it replaces the climate service)."""
    return async_mock_service(hass, "climate", "set_temperature")


def coordinator(entry: MockConfigEntry) -> OndolCoordinator:
    return entry.runtime_data


def entity(hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str) -> str:
    owner = entry.entry_id if key in ("control", "cost_today", "cost_month", "return", "clear_return") else next(iter(entry.subentries))
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{owner}_{key}")
    assert entity_id
    return entity_id


async def refresh_at(hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry, when: str) -> None:
    freezer.move_to(when)
    await coordinator(entry).async_refresh()
    await hass.async_block_till_done()


async def control_on(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": entity(hass, entry, "switch", "control")}, blocking=True
    )
    await hass.async_block_till_done()


async def test_calibration_learns_off_the_event_loop(hass: HomeAssistant, entry: MockConfigEntry):
    room = next(iter(coordinator(entry).rooms.values()))
    now = dt_util.now()

    def nest(hours_ago: float, action: str, temp: float) -> State:
        at = now - timedelta(hours=hours_ago)
        return State(NEST, "heat", {"hvac_action": action, "current_temperature": temp}, at, at, at)

    states = {NEST: [nest(30, "idle", 24.25), nest(20, "heating", 24.25), nest(17, "heating", 24.75)]}
    states[NEST] += [nest(15, "heating", 25.25), nest(14, "idle", 25.25), nest(1, "idle", 24.75)]
    threads = []
    extract = model.extract

    def spy(*args):
        threads.append(threading.current_thread())
        return extract(*args)

    with patch("custom_components.ondol.coordinator.get_instance") as recorder, patch.object(model, "extract", spy):
        recorder.return_value.async_add_executor_job = AsyncMock(return_value=states)
        await coordinator(entry).async_calibrate()
    assert threads and threading.main_thread() not in threads
    assert len(room.samples) == 1
    assert room.params == model.fit(room.samples, now)


async def test_entities(hass: HomeAssistant, entry: MockConfigEntry):
    assert entry.state is ConfigEntryState.LOADED
    climate = hass.states.get(entity(hass, entry, "climate", "room"))
    assert climate.state == "heat"
    assert climate.attributes["current_temperature"] == 25.0
    assert climate.attributes["preset_mode"] == "comfort"
    assert climate.attributes["status"] == "ok"
    assert hass.states.get(entity(hass, entry, "switch", "control")).state == "off"
    assert float(hass.states.get(entity(hass, entry, "sensor", "rise_rate")).state) > 0
    assert "예열 시작" in hass.states.get(entity(hass, entry, "sensor", "next_action")).state
    assert hass.states.get(entity(hass, entry, "sensor", "planned_heating")).state == "0"
    problem = hass.states.get(entity(hass, entry, "binary_sensor", "problem"))
    assert (problem.state, problem.attributes["room"], problem.attributes["kind"]) == ("off", "아기방", None)
    assert climate.attributes["problem"] is None


async def test_advisory_logs_but_sends_nothing(hass, entry, calls, freezer):
    events = async_capture_events(hass, EVENT_ONDOL)
    await refresh_at(hass, freezer, entry, "2026-10-26 17:00:00+09:00")  # preheat for 22:30 sleep
    assert calls == []
    climate = hass.states.get(entity(hass, entry, "climate", "room"))
    assert (climate.attributes["preset_mode"], climate.attributes["temperature"]) == ("sleep", 26.0)
    assert (climate.attributes["nest_setpoint"], climate.attributes["status"]) == (25.5, "advisory")
    assert len(events) == 1 and "제안" in events[0].data["message"] and "25.5" in events[0].data["message"]
    assert hass.states.get(entity(hass, entry, "sensor", "planned_heating")).state == "100"
    assert climate.attributes["hvac_action"] == "heating"  # the plan's valve, while advising
    assert events[0].data["entity_id"] == climate.entity_id

    await refresh_at(hass, freezer, entry, "2026-10-26 17:05:00+09:00")
    assert len(events) == 1  # one line per decision


async def test_control_sends_and_the_nest_confirms(hass, entry, calls, freezer):
    freezer.move_to("2026-10-26 17:00:00+09:00")
    await control_on(hass, entry)
    assert [c.data for c in calls] == [{"entity_id": NEST, "temperature": 25.5}]
    set_nest(hass, temperature=25.5)
    await hass.async_block_till_done()
    room = next(iter(coordinator(entry).rooms.values()))
    assert (room.last_command, room.pending, room.status) == (25.5, None, "ok")
    set_nest(hass, temperature=25.5, action="heating")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 17:01:00+09:00")
    assert hass.states.get(entity(hass, entry, "climate", "room")).attributes["hvac_action"] == "heating"
    await refresh_at(hass, freezer, entry, "2026-10-26 17:10:00+09:00")
    assert len(calls) == 1


async def test_manual_change_holds_until_the_next_block(hass, entry, calls, freezer):
    freezer.move_to("2026-10-26 17:00:00+09:00")
    await control_on(hass, entry)
    set_nest(hass, temperature=25.5)
    await hass.async_block_till_done()

    events = async_capture_events(hass, EVENT_ONDOL)
    set_nest(hass, temperature=27.0)  # someone at the thermostat
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 21:00:00+09:00")
    assert len(calls) == 1
    climate = hass.states.get(entity(hass, entry, "climate", "room"))
    assert (climate.attributes["temperature"], climate.attributes["preset_mode"]) == (27.0, None)
    assert climate.attributes["hold_until"].startswith("2026-10-26T22:30")
    assert any("수동 변경" in e.data["message"] for e in events)

    await refresh_at(hass, freezer, entry, "2026-10-26 22:31:00+09:00")
    assert calls[-1].data["temperature"] == 25.5  # sleep 26 °C, aiming one step low on the way up


async def test_interim_automations_are_ignored_only_while_advising(hass, entry, calls, freezer):
    room = next(iter(coordinator(entry).rooms.values()))

    def automation_sets(temperature: float) -> None:
        hass.bus.async_fire(
            EVENT_CALL_SERVICE,
            {"domain": "climate", "service": "set_temperature", "service_data": {"entity_id": [NEST], "temperature": temperature}},
            context=Context(parent_id="trigger"),
        )
        set_nest(hass, temperature=temperature)

    automation_sets(22.0)
    await hass.async_block_till_done()
    assert room.memory.hold is None  # advisory: plan as if the interim YAML were gone

    await control_on(hass, entry)
    automation_sets(21.0)
    await hass.async_block_till_done()
    assert room.memory.hold is not None and room.memory.hold.target == 21.0  # control: don't fight it


async def test_failures_back_off_then_stop(hass, entry, freezer):
    calls = async_mock_service(hass, "climate", "set_temperature", raise_exception=HomeAssistantError("limit"))
    freezer.move_to("2026-10-26 17:00:00+09:00")
    await control_on(hass, entry)
    assert len(calls) == 1
    await refresh_at(hass, freezer, entry, "2026-10-26 17:01:00+09:00")
    assert len(calls) == 1  # backing off for 5 minutes
    await refresh_at(hass, freezer, entry, "2026-10-26 17:06:00+09:00")
    await refresh_at(hass, freezer, entry, "2026-10-26 17:17:00+09:00")
    assert len(calls) == 3
    climate = hass.states.get(entity(hass, entry, "climate", "room"))
    assert climate.attributes["status"] == "error"
    await refresh_at(hass, freezer, entry, "2026-10-26 17:30:00+09:00")
    assert len(calls) == 3  # 20 minutes until the next try


async def test_unconfirmed_command_counts_as_a_failure(hass, entry, calls, freezer):
    freezer.move_to("2026-10-26 17:00:00+09:00")
    await control_on(hass, entry)
    await refresh_at(hass, freezer, entry, "2026-10-26 17:05:00+09:00")
    assert len(calls) == 1  # waiting for the Nest to report it
    await refresh_at(hass, freezer, entry, "2026-10-26 17:11:00+09:00")
    room = next(iter(coordinator(entry).rooms.values()))
    assert (len(calls), room.failures) == (1, 1)
    await refresh_at(hass, freezer, entry, "2026-10-26 17:17:00+09:00")
    assert len(calls) == 2


async def test_away_and_nest_off(hass, entry, calls, freezer):
    await control_on(hass, entry)
    assert calls == []  # comfort 25 °C is already set
    hass.states.async_set("binary_sensor.away", "on")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 12:01:00+09:00")
    assert calls[-1].data["temperature"] == 20.0

    set_nest(hass, temperature=20.0, mode="off")
    hass.states.async_set("binary_sensor.away", "off")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 12:30:00+09:00")
    assert len(calls) == 1
    assert hass.states.get(entity(hass, entry, "climate", "room")).attributes["status"] == "paused"


async def test_user_settings_on_our_entity_go_straight_to_the_nest(hass, entry, calls):
    sid = next(iter(entry.subentries))
    await coordinator(entry).async_user_target(sid, temperature=24.0)  # even with control off
    assert calls[-1].data == {"entity_id": NEST, "temperature": 24.0}
    await coordinator(entry).async_user_target(sid, preset="eco")
    assert calls[-1].data["temperature"] == 22.0
    climate = hass.states.get(entity(hass, entry, "climate", "room"))
    assert (climate.attributes["preset_mode"], climate.attributes["temperature"]) == ("eco", 22.0)
    assert climate.attributes["hold_until"].startswith("2026-10-26T22:30")


async def test_heating_hours_and_cost_split_at_midnight(hass, entry, freezer):
    freezer.move_to("2026-10-26 23:30:00+09:00")
    set_nest(hass, action="heating")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-27 00:30:00+09:00")
    assert float(hass.states.get(entity(hass, entry, "sensor", "heating_today")).state) == pytest.approx(0.5)
    assert float(hass.states.get(entity(hass, entry, "sensor", "cost_today")).state) == 500
    assert float(hass.states.get(entity(hass, entry, "sensor", "cost_month")).state) == 1000


async def test_restart_keeps_state_and_spots_offline_changes(hass, entry, calls, freezer):
    freezer.move_to("2026-10-26 17:00:00+09:00")
    await control_on(hass, entry)
    set_nest(hass, temperature=25.5)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)

    set_nest(hass, temperature=27.0)  # changed while we were down
    await _setup(hass, entry)
    assert hass.states.get(entity(hass, entry, "switch", "control")).state == "on"
    climate = hass.states.get(entity(hass, entry, "climate", "room"))
    assert (climate.attributes["temperature"], climate.attributes["status"]) == (27.0, "hold")
    assert len(calls) == 1


async def test_logbook_describes_our_events(hass):
    described = {}
    ondol_logbook.async_describe_events(hass, lambda domain, event, fn: described.setdefault(event, fn))

    class FakeEvent:
        data = {"name": "아기방", "message": "Nest 26.0°C", "entity_id": "climate.agibang_ondol"}

    assert described[EVENT_ONDOL](FakeEvent()) == {
        "name": "아기방",
        "message": "Nest 26.0°C",
        "entity_id": "climate.agibang_ondol",
    }


async def test_occupancy_sensor_tracks_real_use(hass: HomeAssistant, freezer: FrozenDateTimeFactory):
    await hass.config.async_set_time_zone("Asia/Seoul")
    freezer.move_to("2026-10-26 07:00:00+09:00")  # Monday, inside last night's eco block
    office = "climate.eobmubang"
    hass.states.async_set(office, "heat", {"temperature": 22.0, "current_temperature": 25.0, "hvac_action": "idle"})
    hass.states.async_set("sensor.outdoor", "10.0")
    hass.states.async_set("binary_sensor.office", "off")
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"outdoor_entity": "sensor.outdoor", "tolerance": 0.5, "won_per_hour": 0},
        unique_id=DOMAIN,
        subentries_data=[
            {
                "data": {
                    **ROOM,
                    "climate_entity": office,
                    "name": "업무방",
                    "follows_daycare": False,
                    "occupancy_entity": "binary_sensor.office",
                    "schedule": "매일 09:00 편안, 23:00 절약",
                },
                "subentry_type": "room",
                "title": "업무방",
                "unique_id": office,
            }
        ],
    )
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    room = next(iter(entry.runtime_data.rooms.values()))
    assert room.plan.reason == "schedule"  # never seen in use yet

    hass.states.async_set("binary_sensor.office", "on")
    await refresh_at(hass, freezer, entry, "2026-10-26 07:05:00+09:00")
    assert room.plan.reason == "schedule"  # five minutes isn't using the room
    await refresh_at(hass, freezer, entry, "2026-10-26 07:11:00+09:00")
    assert (room.plan.reason, room.plan.target) == ("occupied", 25.0)

    freezer.move_to("2026-10-26 08:00:00+09:00")
    hass.states.async_set("binary_sensor.office", "off")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 08:50:00+09:00")
    assert room.plan.reason == "occupied"  # an hour after leaving
    await refresh_at(hass, freezer, entry, "2026-10-26 11:01:00+09:00")
    assert (room.plan.reason, room.plan.target) == ("empty", 22.0)  # nobody since 08:00, block from 09:00

    assert await hass.config_entries.async_unload(entry.entry_id)
    await _setup(hass, entry)  # the last use survives a restart
    last_used = entry.runtime_data.rooms[room.subentry_id].last_used
    assert dt_util.as_local(last_used).isoformat().startswith("2026-10-26T08:00")


async def test_restart_keeps_a_latched_early_stop(hass, entry, freezer):
    set_nest(hass, temperature=26.0, current=26.0)
    await refresh_at(hass, freezer, entry, "2026-10-27 01:00:00+09:00")  # 6 h before 07:00 편안
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.plan.reason == "early_stop"
    assert await hass.config_entries.async_unload(entry.entry_id)

    freezer.move_to("2026-10-27 01:10:00+09:00")
    set_nest(hass, temperature=25.0, current=25.6)  # cooled a little: fresh, it wouldn't stop early yet
    await _setup(hass, entry)
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.plan.reason == "early_stop" and room.memory.early_for is not None


async def test_room_tolerance_and_the_report_after_an_early_stop(hass, entry, freezer):
    events = async_capture_events(hass, EVENT_ONDOL)
    set_nest(hass, temperature=26.0, current=26.0)
    await refresh_at(hass, freezer, entry, "2026-10-27 01:00:00+09:00")
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.plan.reason == "early_stop"  # hub tolerance 0.5: 25.57 °C at 07:00 is enough

    room.tolerance = 0.3  # as set in the room's options
    room.memory.early_for = None
    await refresh_at(hass, freezer, entry, "2026-10-27 01:05:00+09:00")
    assert room.plan.reason == "schedule"  # 25.57 °C would miss 25.7

    room.tolerance = None
    await refresh_at(hass, freezer, entry, "2026-10-27 01:10:00+09:00")
    with patch.object(OndolCoordinator, "async_calibrate") as calibrate:
        set_nest(hass, temperature=26.0, current=25.8)
        await refresh_at(hass, freezer, entry, "2026-10-27 07:01:00+09:00")
    assert calibrate.called  # learn from the night at once
    assert any(e.data["message"] == "조기 종료 결과: 07:00 예상 25.6°C, 실제 25.8°C" for e in events)


async def _airing_entry(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> MockConfigEntry:
    await hass.config.async_set_time_zone("Asia/Seoul")
    freezer.move_to("2026-10-26 12:00:00+09:00")
    set_nest(hass)
    hass.states.async_set("sensor.outdoor", "10.0")
    hass.states.async_set("cover.window", "closed")
    hass.states.async_set("sensor.fine", "28.6")
    hass.states.async_set("sensor.co2", "1400")
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"outdoor_entity": "sensor.outdoor", "tolerance": 0.5, "won_per_hour": 0},
        unique_id=DOMAIN,
        subentries_data=[
            {
                "data": {
                    **ROOM,
                    "follows_daycare": False,
                    "window_entities": ["cover.window"],
                    "fine_temperature_entity": "sensor.fine",
                    "co2_entity": "sensor.co2",
                },
                "subentry_type": "room",
                "title": "아기방",
                "unique_id": NEST,
            }
        ],
    )
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    return entry


async def test_an_open_window_stops_heating_and_a_hold_comes_back(hass, freezer):
    entry = await _airing_entry(hass, freezer)
    calls = async_mock_service(hass, "climate", "set_temperature")
    await control_on(hass, entry)
    set_nest(hass, temperature=27.0)  # someone wants it warmer: a hold until 22:30
    await hass.async_block_till_done()
    room = next(iter(entry.runtime_data.rooms.values()))
    assert room.plan.reason == "hold" and calls == []

    freezer.move_to("2026-10-26 12:10:00+09:00")
    hass.states.async_set("cover.window", "open")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 12:11:00+09:00")
    assert (room.plan.reason, room.plan.text) == ("airing", "환기 중 (12:10부터)")
    assert calls[-1].data["temperature"] == 18.0
    set_nest(hass, temperature=18.0)
    await hass.async_block_till_done()

    hass.states.async_set("cover.window", "closed")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 12:31:00+09:00")
    assert room.plan.reason == "hold" and calls[-1].data["temperature"] == 27.0  # their value is back


async def test_a_window_opened_by_hand_is_spotted_from_the_air(hass, freezer):
    entry = await _airing_entry(hass, freezer)
    room = next(iter(entry.runtime_data.rooms.values()))
    for minute in range(1, 21):  # Awair-like readings every minute: -0.5 °C and -45 % CO₂ in minutes 6-15
        freezer.move_to(f"2026-10-26 12:{minute:02d}:00+09:00")
        falling = min(max(minute - 5, 0), 10)
        hass.states.async_set("sensor.fine", str(round(28.6 - 0.05 * falling, 2)))
        hass.states.async_set("sensor.co2", str(round(1400 - 63 * falling)))
        await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 12:20:30+09:00")
    assert room.plan.reason == "airing"
    assert "12:06" <= f"{room.plan.airing_since:%H:%M}" <= "12:08"  # the fall, not the 15 min before it
    await refresh_at(hass, freezer, entry, "2026-10-26 13:00:00+09:00")
    assert room.plan.reason != "airing"  # it stopped falling: the plan resumes


async def test_an_airing_shows_from_when_the_window_opened(hass, freezer):
    """2026-11-02: windows opened at 10:02 read "환기 중 (09:49부터)" once the air's fall was spotted,
    dated back the whole DROP_WINDOW, until the airing ended."""
    entry = await _airing_entry(hass, freezer)
    room = next(iter(entry.runtime_data.rooms.values()))

    async def reading(minute: int) -> None:  # Awair-like: a step of noise, then falling fast from 12:06
        freezer.move_to(f"2026-10-26 12:{minute:02d}:00+09:00")
        falling = max(minute - 5, 0)
        hass.states.async_set("sensor.fine", str(round(28.5 - 0.3 * falling if falling else 28.5 + minute % 2 / 10, 1)))
        hass.states.async_set("sensor.co2", str(1400 - 100 * falling if falling else 1400 + 2 * (-1) ** minute))
        await hass.async_block_till_done()

    for minute in range(1, 5):
        await reading(minute)
    freezer.move_to("2026-10-26 12:04:30+09:00")
    hass.states.async_set("cover.window", "open")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 12:04:40+09:00")
    assert room.plan.text == "환기 중 (12:04부터)"

    for minute in range(5, 10):
        await reading(minute)
    await refresh_at(hass, freezer, entry, "2026-10-26 12:09:30+09:00")
    assert room.plan.text == "환기 중 (12:04부터)"  # the air's fall is spotted now: still the window's time

    for minute in range(10, 12):
        await reading(minute)
    freezer.move_to("2026-10-26 12:11:30+09:00")
    hass.states.async_set("cover.window", "closed")
    await hass.async_block_till_done()
    for minute in range(12, 14):
        await reading(minute)
    await refresh_at(hass, freezer, entry, "2026-10-26 12:13:30+09:00")
    assert room.plan.text == "환기 중 (12:04부터)"  # shut, still falling: the same airing


async def test_turning_a_nest_back_on_is_not_a_manual_change(hass, entry, freezer):
    set_nest(hass, temperature=None, mode="off")
    await hass.async_block_till_done()
    set_nest(hass, temperature=26.0)  # back on: the Nest brings back its old setpoint
    await hass.async_block_till_done()
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.memory.hold is None


async def test_a_setting_made_while_away_stays_and_older_holds_go(hass, entry, freezer):
    events = async_capture_events(hass, EVENT_ONDOL)
    calls = async_mock_service(hass, "climate", "set_temperature")
    await control_on(hass, entry)
    set_nest(hass, temperature=27.0)  # a hold set while home
    await hass.async_block_till_done()
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.plan.reason == "hold"

    hass.states.async_set("binary_sensor.away", "on")  # everyone left
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 12:30:00+09:00")
    assert room.memory.hold is None and calls[-1].data["temperature"] == 20.0
    assert any(e.data["message"] == "외출 시작: 수동 27.0°C 해제" for e in events)
    set_nest(hass, temperature=20.0)
    await hass.async_block_till_done()

    freezer.move_to("2026-10-26 21:40:00+09:00")
    set_nest(hass, temperature=26.5)  # warming the room on the way home
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 21:41:00+09:00")
    assert (room.plan.reason, room.plan.target, len(calls)) == ("hold", 26.5, 1)  # not put back to 20

    assert await hass.config_entries.async_unload(entry.entry_id)  # a restart, still away
    await _setup(hass, entry)
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.memory.hold is not None and room.plan.reason == "hold"


def problem_state(hass: HomeAssistant, entry: MockConfigEntry):
    return hass.states.get(entity(hass, entry, "binary_sensor", "problem"))


async def test_a_room_heating_without_warming_is_a_problem_until_it_warms(hass, entry, freezer):
    events = async_capture_events(hass, EVENT_ONDOL)
    set_nest(hass, temperature=26.0, current=25.3, action="heating")  # the Nest calls for heat from 12:00
    await hass.async_block_till_done()
    for minutes in range(15, 4 * 60 + 1, 15):
        if minutes == 60:
            set_nest(hass, temperature=26.0, current=24.8, action="heating")  # cooler by a display step
        await refresh_at(hass, freezer, entry, f"2026-10-26 {12 + minutes // 60:02d}:{minutes % 60:02d}:00+09:00")
        if minutes == 3 * 60:
            assert problem_state(hass, entry).state == "off"  # judged after the dead time and 1.5 h
    problem = problem_state(hass, entry)
    reason = "3시간 15분째 난방 중인데 오히려 0.5° 내려갔어요. 구동기나 단지 난방 공급을 확인해 주세요."
    assert (problem.state, problem.attributes["kind"], problem.attributes["reason"]) == ("on", "no_heat", reason)
    assert problem.attributes["since"] == "2026-10-26T12:00:00+09:00"
    assert problem.attributes["retried"] is None  # control is off: hands off the Nest
    assert any(e.data["message"] == "제어가 꺼져 있어 구동기를 껐다 켜 보지는 않음" for e in events)
    assert hass.states.get(entity(hass, entry, "climate", "room")).attributes["problem"] == reason

    assert await hass.config_entries.async_unload(entry.entry_id)  # a restart keeps it
    await _setup(hass, entry)
    assert problem_state(hass, entry).attributes["reason"] == reason

    set_nest(hass, temperature=26.0, current=25.3, action="heating")  # warming again
    await refresh_at(hass, freezer, entry, "2026-10-26 16:20:00+09:00")
    assert problem_state(hass, entry).state == "off"
    assert hass.states.get(entity(hass, entry, "climate", "room")).attributes["problem"] is None


async def _stuck_from_noon(hass, entry, freezer) -> None:
    """Someone set 26.5 at noon (a hold until 22:30); the Nest calls for heat and the room only falls."""
    set_nest(hass, temperature=26.5, current=25.3, action="heating")
    await hass.async_block_till_done()
    for minutes in range(15, 3 * 60 + 16, 15):
        if minutes == 60:
            set_nest(hass, temperature=26.5, current=24.8, action="heating")
        await refresh_at(hass, freezer, entry, f"2026-10-26 {12 + minutes // 60:02d}:{minutes % 60:02d}:00+09:00")


async def test_a_room_that_doesnt_warm_gets_one_retry_that_keeps_the_hold(hass, entry, calls, freezer):
    """2026-11-19: lowering the Nest for 20 s restarted 아기방's stuck actuator; ondol does it once by itself."""
    events = async_capture_events(hass, EVENT_ONDOL)
    await control_on(hass, entry)
    await _stuck_from_noon(hass, entry, freezer)  # flagged at 15:15
    room = next(iter(coordinator(entry).rooms.values()))
    hold = room.memory.hold
    assert hold is not None and hold.target == 26.5
    assert [c.data["temperature"] for c in calls] == [24.0]  # under the room's 24.8: the call stops
    assert problem_state(hass, entry).attributes["retried"] == "2026-10-26T15:15:00+09:00"
    assert any(e.data["message"] == "온도가 오르지 않아 구동기를 껐다 켜 봄: Nest 24.0°C로 30초, 다시 26.5°C" for e in events)

    set_nest(hass, temperature=24.0, current=24.8)  # the Nest takes it: not a person's change
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 15:15:20+09:00")
    assert [c.data["temperature"] for c in calls] == [24.0]  # still shut
    await refresh_at(hass, freezer, entry, "2026-10-26 15:15:31+09:00")
    assert [c.data["temperature"] for c in calls] == [24.0, 26.5]  # the person's value back
    set_nest(hass, temperature=26.5, current=24.8, action="heating")
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-26 15:20:00+09:00")
    assert room.toggle is None and room.memory.hold == hold  # the hold as it was
    assert not any("수동 변경" in e.data["message"] for e in events[1:])

    await refresh_at(hass, freezer, entry, "2026-10-26 16:00:00+09:00")
    assert len(calls) == 2  # one retry per problem

    set_nest(hass, temperature=26.5, current=25.3, action="heating")  # the actuator turns again
    await refresh_at(hass, freezer, entry, "2026-10-26 16:30:00+09:00")
    assert problem_state(hass, entry).state == "off"
    assert any(e.data["message"] == "구동기를 껐다 켠 뒤 다시 데워짐" for e in events)


async def test_a_restart_during_a_retry_still_gives_the_setpoint_back(hass, entry, calls, freezer):
    await control_on(hass, entry)
    await _stuck_from_noon(hass, entry, freezer)
    set_nest(hass, temperature=24.0, current=24.8)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.move_to("2026-10-26 15:17:00+09:00")
    await _setup(hass, entry)
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.memory.hold is not None and room.memory.hold.target == 26.5  # 24.0 isn't taken as a hold
    assert calls[-1].data["temperature"] == 26.5


async def test_an_offline_or_failing_nest_is_a_problem(hass, entry, freezer):
    hass.states.async_set(NEST, "unavailable", {})
    await refresh_at(hass, freezer, entry, "2026-10-26 12:29:00+09:00")
    assert problem_state(hass, entry).state == "off"
    await refresh_at(hass, freezer, entry, "2026-10-26 12:31:00+09:00")
    problem = problem_state(hass, entry)
    assert (problem.state, problem.attributes["kind"], problem.attributes["since"]) == (
        "on",
        "offline",
        "2026-10-26T12:00:00+09:00",
    )
    assert problem.attributes["reason"] == "Nest 연결이 30분 넘게 끊겨서 일정대로 맞추지 못하고 있어요."
    set_nest(hass)
    await refresh_at(hass, freezer, entry, "2026-10-26 12:32:00+09:00")
    assert problem_state(hass, entry).state == "off"

    async_mock_service(hass, "climate", "set_temperature", raise_exception=HomeAssistantError("limit"))
    freezer.move_to("2026-10-26 17:00:00+09:00")
    await control_on(hass, entry)
    for when in ("17:06", "17:17"):
        await refresh_at(hass, freezer, entry, f"2026-10-26 {when}:00+09:00")
    problem = problem_state(hass, entry)
    assert (problem.state, problem.attributes["kind"], problem.attributes["since"]) == (
        "on",
        "failing",
        "2026-10-26T17:00:00+09:00",
    )
    assert problem.attributes["reason"] == "Nest가 온도 변경을 계속 받지 않아요 (3회 실패)."

    hass.states.async_set(NEST, "unavailable", {})
    await refresh_at(hass, freezer, entry, "2026-10-26 17:48:00+09:00")
    assert problem_state(hass, entry).attributes["kind"] == "offline"  # shown first

    calls = async_mock_service(hass, "climate", "set_temperature")
    set_nest(hass)
    await refresh_at(hass, freezer, entry, "2026-10-26 17:49:00+09:00")
    assert problem_state(hass, entry).attributes["kind"] == "failing"
    assert [c.data["temperature"] for c in calls] == [25.5]  # retried once back
    set_nest(hass, temperature=25.5)  # the Nest takes it
    await refresh_at(hass, freezer, entry, "2026-10-26 17:50:00+09:00")
    assert problem_state(hass, entry).state == "off"


async def test_an_early_stop_sees_a_fall_the_nest_hasnt_reported(hass, freezer):
    """The Nest reports in ~0.5 °C steps, so at 01:00 it can still show 23:00's 26.3 while the room is
    0.5 lower; the finer sensor's fall since that report counts (아기방, 2026-11-17)."""
    entry = await _airing_entry(hass, freezer)
    room = next(iter(entry.runtime_data.rooms.values()))
    set_nest(hass, temperature=26.0)  # someone's setting at noon, held until 22:30
    hass.states.async_set("sensor.fine", "28.8")
    freezer.move_to("2026-10-26 23:00:00+09:00")
    set_nest(hass, temperature=26.0, current=26.3)
    await hass.async_block_till_done()
    for hm, fine in (("23:40", "28.7"), ("00:20", "28.5"), ("00:50", "28.3")):
        freezer.move_to(f"2026-10-2{6 if hm > '12' else 7} {hm}:00+09:00")
        hass.states.async_set("sensor.fine", fine)
        await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, "2026-10-27 01:00:00+09:00")  # 6 h before 07:00
    assert (room.plan.reason, room.plan.setpoint) == ("schedule", 26.0)  # 25.8 won't last until 07:00

    hass.states.async_set("sensor.fine", "28.8")  # back where it was when the Nest reported
    await refresh_at(hass, freezer, entry, "2026-10-27 01:05:00+09:00")
    assert room.plan.reason == "early_stop"


async def test_a_heat_pulse_holds_off_an_early_stop_until_it_settles(hass, entry, freezer):
    room = next(iter(coordinator(entry).rooms.values()))
    set_nest(hass, temperature=26.0, current=26.0)  # someone's setting at noon, held until 22:30
    await hass.async_block_till_done()
    freezer.move_to("2026-10-27 00:00:00+09:00")
    set_nest(hass, temperature=26.0, current=26.0, action="heating")
    await hass.async_block_till_done()
    freezer.move_to("2026-10-27 00:30:00+09:00")
    set_nest(hass, temperature=26.0, current=26.0)
    await hass.async_block_till_done()
    assert room.last_run == (dt_util.parse_datetime("2026-10-27 00:00:00+09:00"), dt_util.parse_datetime("2026-10-27 00:30:00+09:00"))
    await refresh_at(hass, freezer, entry, "2026-10-27 01:00:00+09:00")
    assert room.plan.reason == "schedule"  # 30 min after a 30-min pulse: the room is at its peak
    await refresh_at(hass, freezer, entry, "2026-10-27 02:30:00+09:00")
    assert room.plan.reason == "early_stop"  # coast_time + 1 h after it


async def test_once_warming_again_the_call_is_judged_afresh(hass, freezer):
    """Recovering, the room is still below where the call began: that isn't a second problem (the
    2026-11-19 replay flapped on and off every few minutes until this)."""
    entry = await _airing_entry(hass, freezer)
    set_nest(hass, temperature=26.0, current=25.3, action="heating")  # someone's 26 at noon, and a call
    hass.states.async_set("sensor.fine", "28.6")
    await hass.async_block_till_done()
    for minutes in range(5, 3 * 60 + 16, 5):
        hass.states.async_set("sensor.fine", str(round(28.6 - 0.2 * minutes / 60, 1)))  # falling 0.2 °C/h
        await refresh_at(hass, freezer, entry, f"2026-10-26 {12 + minutes // 60:02d}:{minutes % 60:02d}:00+09:00")
    assert problem_state(hass, entry).state == "on"  # 15:15, Awair 28.6 -> 28.0
    hass.states.async_set("sensor.fine", "28.3")  # up 0.3 from its low
    await refresh_at(hass, freezer, entry, "2026-10-26 15:30:00+09:00")
    assert problem_state(hass, entry).state == "off"
    for when in ("15:35", "15:50", "16:30"):  # still 0.3 under the call's start
        await refresh_at(hass, freezer, entry, f"2026-10-26 {when}:00+09:00")
        assert problem_state(hass, entry).state == "off"


async def set_return(hass: HomeAssistant, entry: MockConfigEntry, when: str) -> None:
    await hass.services.async_call(
        "datetime", "set_value", {"entity_id": entity(hass, entry, "datetime", "return"), "datetime": when}, blocking=True
    )


async def test_a_planned_return_is_kept_until_cleared(hass, entry, freezer):
    events = async_capture_events(hass, EVENT_ONDOL)
    await set_return(hass, entry, "2026-10-26 09:00:00+09:00")  # already past at noon
    assert coordinator(entry).return_at is None
    assert events[-1].data["message"] == "귀가 예정 지움: 10월 26일 09:00은 지난 시각"
    await set_return(hass, entry, "2026-10-27 23:00:00+09:00")
    eid = entity(hass, entry, "datetime", "return")
    assert hass.states.get(eid).state == "2026-10-27T14:00:00+00:00"
    assert events[-1].data == {
        "name": "온돌 난방",
        "message": "귀가 예정 10월 27일 23:00: 외출 중이면 그때 맞춰 방마다 데움",
        "entity_id": eid,
    }
    assert await hass.config_entries.async_unload(entry.entry_id)  # kept across a restart
    await _setup(hass, entry)
    assert hass.states.get(eid).state == "2026-10-27T14:00:00+00:00"
    await hass.services.async_call("button", "press", {"entity_id": entity(hass, entry, "button", "clear_return")}, blocking=True)
    assert hass.states.get(eid).state == "unknown"
    assert events[-1].data["message"] == "귀가 예정 지움: 지우기 버튼"


async def test_rooms_preheat_for_a_planned_return_until_the_family_is_back(hass, entry, freezer):
    events = async_capture_events(hass, EVENT_ONDOL)
    hass.states.async_set("binary_sensor.away", "on")
    await refresh_at(hass, freezer, entry, "2026-10-26 12:00:00+09:00")  # the room at 25.0
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.plan.reason == "away"
    await set_return(hass, entry, "2026-10-26 23:00:00+09:00")
    eid = entity(hass, entry, "datetime", "return")
    first = hass.states.get(eid).attributes["first_preheat"]
    start = dt_util.parse_datetime(first)
    assert dt_util.parse_datetime("2026-10-26 16:00:00+09:00") < start < dt_util.parse_datetime("2026-10-26 18:00:00+09:00")
    assert hass.states.get(eid).attributes["preheat_starts"] == {"아기방": first}
    assert room.plan.next_text == f"{start:%H:%M} 예열 시작 → 23:00 수면 26.0°C"
    await refresh_at(hass, freezer, entry, (start + timedelta(minutes=5)).isoformat())
    assert (room.plan.reason, room.plan.target) == ("preheat", 26.0)
    assert any(e.data["message"].startswith("귀가 예정 23:00에 맞춰 예열 시작: 예열: 23:00 수면 26.0°C") for e in events)

    hass.states.async_set("binary_sensor.away", "off")  # home
    await hass.async_block_till_done()
    await refresh_at(hass, freezer, entry, (start + timedelta(minutes=10)).isoformat())
    assert coordinator(entry).return_at is None and room.plan.reason != "away"
    assert any(e.data["message"] == "귀가 예정 지움: 귀가함" for e in events)


async def test_an_overdue_or_passed_return_is_dropped(hass, entry, freezer):
    events = async_capture_events(hass, EVENT_ONDOL)
    hass.states.async_set("binary_sensor.away", "on")
    await set_return(hass, entry, "2026-10-26 13:00:00+09:00")
    await refresh_at(hass, freezer, entry, "2026-10-26 15:59:00+09:00")
    room = next(iter(coordinator(entry).rooms.values()))
    assert room.plan.reason == "preheat"  # late: kept ready
    await refresh_at(hass, freezer, entry, "2026-10-26 16:00:00+09:00")
    assert coordinator(entry).return_at is None and room.plan.reason == "away"
    assert any(e.data["message"] == "귀가 예정 지움: 13:00에서 3시간이 지나도 외출 중이라 외출 온도로 돌아감" for e in events)

    hass.states.async_set("binary_sensor.away", "off")
    await refresh_at(hass, freezer, entry, "2026-10-26 17:00:00+09:00")
    await set_return(hass, entry, "2026-10-26 18:00:00+09:00")  # a trip that didn't happen
    await refresh_at(hass, freezer, entry, "2026-10-26 18:01:00+09:00")
    assert coordinator(entry).return_at is None
    assert any(e.data["message"] == "귀가 예정 지움: 집에 있는 동안 시각이 지남" for e in events)
