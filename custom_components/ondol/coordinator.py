"""Runs the rooms: watches the Nests and inputs, plans every few minutes, and (with control on)
sends Nest setpoints within the Nest rate limits. With control off it only logs what it would do.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
import logging
from typing import Any

from homeassistant.components.climate import (
    ATTR_CURRENT_TEMPERATURE,
    ATTR_HVAC_ACTION,
    ATTR_PRESET_MODE,
    DOMAIN as CLIMATE_DOMAIN,
    PRESET_ECO,
    SERVICE_SET_TEMPERATURE,
    HVACAction,
    HVACMode,
)
from homeassistant.components.recorder import get_instance, history
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_ENTITY_ID,
    ATTR_SERVICE_DATA,
    ATTR_TEMPERATURE,
    EVENT_CALL_SERVICE,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import model, planner, problems, schedule
from .const import (
    CONF_CLIMATE,
    CONF_CO2,
    CONF_DAYCARE,
    CONF_FINE,
    CONF_FOLLOWS_DAYCARE,
    CONF_OCCUPANCY,
    CONF_NAME,
    CONF_OUTDOOR,
    CONF_PRESENCE,
    CONF_SCHEDULE,
    CONF_TOLERANCE,
    CONF_WINDOWS,
    CONF_WON_PER_HOUR,
    DEFAULT_TOLERANCE,
    DOMAIN,
    EVENT_ONDOL,
    MIN_SETPOINT,
    PRESETS,
    SUBENTRY_ROOM,
)

LOGGER = logging.getLogger(__package__)

# Nest allows 5 commands/min and 100/hour per device, shared with every other app; stay far below
PER_MINUTE = 2
PER_HOUR = 12
CONFIRM_WITHIN = timedelta(minutes=10)  # the Nest reports a new setpoint through Pub/Sub
MAX_FAILURES = 3
IN_USE_AFTER = timedelta(minutes=10)  # someone walking past an occupancy sensor isn't using the room
RETURN_GRACE = timedelta(hours=3)  # still away this long after a planned return: it isn't happening
TOGGLE_FOR = timedelta(seconds=30)  # a stuck actuator gets its call shut this long, then given back
TOGGLE_RESEND = timedelta(minutes=2)  # the setpoint given back not reported yet: send it again
REPORT_STEP = 0.5  # °C a Nest's room moves before it reports again, so its reading is never further off
HISTORY_DAYS = 7
OFF = (None, STATE_UNAVAILABLE, STATE_UNKNOWN)
WINDOW_OPEN = ("open", "opening", "closing", STATE_ON)  # a pusher on its way is still open


@dataclass
class RoomState:
    subentry_id: str
    name: str
    nest: str
    room: planner.Room
    params: model.Params = field(default_factory=model.Params)
    samples: list[dict] = field(default_factory=list)
    memory: planner.Memory = field(default_factory=planner.Memory)
    plan: planner.Plan | None = None
    status: str = "starting"  # ok | advisory | hold | paused | unavailable | error
    entity_id: str | None = None  # our climate entity, for logbook entries
    last_command: float | None = None  # last setpoint the Nest confirmed for us
    pending: tuple[float, datetime] | None = None
    sent: deque[datetime] = field(default_factory=deque)
    failures: int = 0
    retry_at: datetime | None = None
    heating_since: datetime | None = None  # moved on as heating hours are counted
    run_since: datetime | None = None  # start of the Nest's heating run going on
    last_run: tuple[datetime, datetime] | None = None
    today: list = field(default_factory=lambda: ["", 0.0])  # [date, hours]
    month: list = field(default_factory=lambda: ["", 0.0])  # [YYYY-MM, hours]
    checked: bool = False  # compared the Nest with last_command after a restart
    last_call: tuple[datetime, str] | None = None  # someone else's climate call on this Nest: (when, origin)
    occupancy: str | None = None  # binary sensor, on = someone in the room
    fine: str | None = None  # finer temperature sensor, for learning how fast the room cools
    fine_at_report: float | None = None  # its reading when the Nest last reported a new temperature
    windows: list[str] = field(default_factory=list)  # open = airing
    co2: str | None = None
    recent: dict[str, deque] = field(default_factory=dict)  # fine/CO₂ readings of the last half hour
    aired_until: datetime | None = None  # last time it was being aired
    airing_since: datetime | None = None  # start of the airing going on, as shown
    tolerance: float | None = None  # overrides the hub's
    last_used: datetime | None = None  # last time someone had been in the room for IN_USE_AFTER
    logged: tuple | None = None
    run: problems.Run | None = None  # the Nest calling for heat, to spot a room that doesn't warm
    no_heat: problems.Problem | None = None  # stays until the room warms or the Nest leaves heat mode
    offline_since: datetime | None = None
    failing_since: datetime | None = None  # first failure of the current streak
    problem: problems.Problem | None = None  # the one shown
    retried: datetime | None = None  # when the current no_heat got its one retry
    return_logged: datetime | None = None  # the planned return whose preheat start was logged
    toggle: dict | None = None  # that retry in flight: stage (below | restore), below, before, at


class OndolCoordinator(DataUpdateCoordinator[None]):
    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(minutes=5))
        options = entry.options
        self.presence: str | None = options.get(CONF_PRESENCE)
        self.daycare: str | None = options.get(CONF_DAYCARE)
        self.outdoor_entity: str = options[CONF_OUTDOOR]
        self.tolerance: float = options.get(CONF_TOLERANCE, DEFAULT_TOLERANCE)
        self.won_per_hour: float = options.get(CONF_WON_PER_HOUR) or 0.0
        self.control = False
        self.away_since: datetime | None = None
        self.return_at: datetime | None = None  # a planned return: rooms preheat for it while away
        self.rooms: dict[str, RoomState] = {}
        self._outdoor = model.REFERENCE_OUTDOOR
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self._context = Context()  # marks our own service calls in the logbook

    # ---- lifecycle -------------------------------------------------------------------------

    async def _async_setup(self) -> None:
        stored = await self._store.async_load() or {}
        self.control = stored.get("control", False)
        self.away_since = _when(stored.get("away_since"))  # survives a restart mid-away
        self.return_at = _when(stored.get("return_at"))
        saved = stored.get("rooms", {})
        for subentry in self.config_entry.subentries.values():
            if subentry.subentry_type != SUBENTRY_ROOM:
                continue
            data = subentry.data
            room = RoomState(
                subentry_id=subentry.subentry_id,
                name=data.get(CONF_NAME) or subentry.title,
                nest=data[CONF_CLIMATE],
                room=planner.Room(
                    presets={preset: float(data[preset]) for preset in PRESETS},
                    entries=schedule.parse(data[CONF_SCHEDULE]),
                    follows_daycare=data.get(CONF_FOLLOWS_DAYCARE, False),
                ),
                occupancy=data.get(CONF_OCCUPANCY),
                fine=data.get(CONF_FINE),
                windows=list(data.get(CONF_WINDOWS) or []),
                co2=data.get(CONF_CO2),
                tolerance=data.get(CONF_TOLERANCE),
            )
            self._restore(room, saved.get(subentry.subentry_id, {}))
            # known from the last run, so logbook lines from the first refresh land on the entity too
            room.entity_id = er.async_get(self.hass).async_get_entity_id(
                CLIMATE_DOMAIN, DOMAIN, f"{subentry.subentry_id}_room"
            )
            self.rooms[subentry.subentry_id] = room

    async def async_start(self) -> None:
        entry = self.config_entry
        by_nest = {room.nest: room for room in self.rooms.values()}
        entry.async_on_unload(
            async_track_state_change_event(self.hass, list(by_nest), partial(self._nest_changed, by_nest))
        )
        entry.async_on_unload(
            self.hass.bus.async_listen(EVENT_CALL_SERVICE, partial(self._service_called, by_nest), _climate_call)
        )
        inputs = [e for e in (self.presence, self.daycare, self.outdoor_entity) if e]
        inputs += [room.occupancy for room in self.rooms.values() if room.occupancy]
        inputs += [w for room in self.rooms.values() for w in room.windows]
        readings = {e: room for room in self.rooms.values() for e in (room.fine, room.co2) if e}
        if readings:
            entry.async_on_unload(
                async_track_state_change_event(self.hass, list(readings), partial(self._reading, readings))
            )
        entry.async_on_unload(async_track_state_change_event(self.hass, inputs, self._input_changed))
        entry.async_on_unload(async_track_time_change(self.hass, self._calibrate_daily, hour=4, minute=30, second=0))
        entry.async_create_background_task(self.hass, self.async_calibrate(), f"{DOMAIN}_calibrate")

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        await self._store.async_save(self._snapshot())

    # ---- persistence -----------------------------------------------------------------------

    def _restore(self, room: RoomState, saved: dict) -> None:
        room.params = model.Params.from_dict(saved.get("params"))
        room.samples = saved.get("samples", [])
        room.last_command = saved.get("last_command")
        room.today = saved.get("today", room.today)
        room.month = saved.get("month", room.month)
        used = saved.get("last_used")  # unknown until someone has used the room: plain schedule
        room.last_used = datetime.fromisoformat(used) if used else None
        if hold := saved.get("hold"):
            room.memory.hold = planner.Hold(
                hold["target"], datetime.fromisoformat(hold["until"]), hold.get("preset"), _when(hold.get("since"))
            )
        # in-flight decisions, so a restart mid-preheat or mid-night keeps them
        mem = saved.get("memory") or {}
        room.memory.preheat_for, room.memory.early_for = _when(mem.get("preheat_for")), _when(mem.get("early_for"))
        room.memory.phase = mem.get("phase", "normal")
        room.memory.phase_target, room.memory.phase_since = mem.get("phase_target"), _when(mem.get("phase_since"))
        room.memory.early_since, room.memory.early_predicted = _when(mem.get("early_since")), mem.get("early_predicted")
        room.memory.early_cancelled = _when(mem.get("early_cancelled"))
        watch = saved.get("watch") or {}
        room.run = problems.Run.from_dict(watch.get("run"))
        if no_heat := watch.get("no_heat"):
            room.no_heat = problems.Problem("no_heat", datetime.fromisoformat(no_heat["since"]), no_heat["reason"])
        room.offline_since = _when(watch.get("offline_since"))
        room.retried = _when(watch.get("retried"))
        if toggle := watch.get("toggle"):  # a restart mid-retry still gives the setpoint back
            room.toggle = {**toggle, "at": datetime.fromisoformat(toggle["at"])}

    def _snapshot(self) -> dict[str, Any]:
        now = dt_util.now()
        rooms = {}
        for sid, room in self.rooms.items():
            self._settle(room, now)
            hold, mem = room.memory.hold, room.memory
            rooms[sid] = {
                "params": room.params.as_dict(),
                "samples": room.samples,
                "last_command": room.last_command,
                "today": room.today,
                "month": room.month,
                "last_used": room.last_used.isoformat() if room.last_used else None,
                "hold": {
                    "target": hold.target,
                    "until": hold.until.isoformat(),
                    "preset": hold.preset,
                    "since": _iso(hold.since),
                }
                if hold
                else None,
                "memory": {
                    "preheat_for": _iso(mem.preheat_for),
                    "early_for": _iso(mem.early_for),
                    "phase": mem.phase,
                    "phase_target": mem.phase_target,
                    "phase_since": _iso(mem.phase_since),
                    "early_since": _iso(mem.early_since),
                    "early_predicted": mem.early_predicted,
                    "early_cancelled": _iso(mem.early_cancelled),
                },
                "watch": {
                    "run": room.run.as_dict() if room.run else None,
                    "no_heat": {"since": room.no_heat.since.isoformat(), "reason": room.no_heat.reason}
                    if room.no_heat
                    else None,
                    "offline_since": _iso(room.offline_since),
                    "retried": _iso(room.retried),
                    "toggle": {**room.toggle, "at": room.toggle["at"].isoformat()} if room.toggle else None,
                },
            }
        return {
            "control": self.control,
            "away_since": _iso(self.away_since),
            "return_at": _iso(self.return_at),
            "rooms": rooms,
        }

    def _save(self) -> None:
        self._store.async_delay_save(self._snapshot, 30)

    # ---- inputs ------------------------------------------------------------------------------

    def _is_on(self, entity_id: str | None) -> bool:
        """Unavailable reads as off: not certainly away, not at daycare."""
        state = self.hass.states.get(entity_id) if entity_id else None
        return state is not None and state.state == STATE_ON

    def outdoor(self) -> float:
        state = self.hass.states.get(self.outdoor_entity)
        try:
            self._outdoor = float(state.state)  # type: ignore[union-attr]
        except (AttributeError, TypeError, ValueError):
            pass  # keep the last good reading
        return self._outdoor

    @callback
    def _reading(self, readings: dict[str, RoomState], event: Event[EventStateChangedData]) -> None:
        """Keep the last half hour of a room's fine temperature and CO₂, to spot an opened window."""
        new = event.data["new_state"]
        if new is None or not _number(new.state):
            return
        recent = readings[event.data["entity_id"]].recent.setdefault(event.data["entity_id"], deque())
        recent.append((new.last_updated, float(new.state)))
        while recent and new.last_updated - recent[0][0] > 2 * model.DROP_WINDOW:
            recent.popleft()

    def _airing(self, room: RoomState, now: datetime) -> tuple[datetime | None, bool]:
        """(since when the room is being aired or None, whether an airing ended within the hour)."""
        since = None
        for entity_id in room.windows:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state in WINDOW_OPEN and now - state.last_changed <= model.AIRING_MAX:
                opened = dt_util.as_local(state.last_changed)
                since = min(since or opened, opened)
        fine = list(room.recent.get(room.fine, ())) if room.fine else None
        co2 = list(room.recent.get(room.co2, ())) if room.co2 else None
        drops = model.fast_drops(fine, co2)
        if drops and now - drops[-1][1] <= model.DROP_WINDOW:  # still falling a moment ago
            # an open window knows when it opened; the air only roughly when it began to fall
            since = since or dt_util.as_local(model.drop_began(fine or co2 or [], drops[-1][0]))
        if since is not None:
            room.aired_until = now
            # one airing keeps the start it showed first: a window shutting mid-airing doesn't hand it
            # to the air's later guess
            room.airing_since = since = min(room.airing_since or since, since)
            return since, False
        room.airing_since = None
        return None, room.aired_until is not None and now - room.aired_until < model.AIRING_SETTLE

    def _reading_of(self, entity_id: str | None) -> float | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        return float(state.state) if state is not None and _number(state.state) else None

    def _fresh(self, room: RoomState, temp: Any) -> float | None:
        """The room now: the Nest's last report moved on by what the finer sensor has seen since
        (its offset cancels out), never further than the Nest would have let pass unreported."""
        fine = self._reading_of(room.fine)
        if fine is None or room.fine_at_report is None or not _number(temp):
            return None
        reading = float(temp)
        return min(max(reading + fine - room.fine_at_report, reading - REPORT_STEP), reading + REPORT_STEP)

    def _used_ago(self, room: RoomState, now: datetime) -> float | None:
        """Hours since the room was last in use (0 while it is), None without an occupancy sensor."""
        if not room.occupancy:
            return None
        state = self.hass.states.get(room.occupancy)
        if state is not None and state.state == STATE_ON and now - state.last_changed >= IN_USE_AFTER:
            room.last_used = now
        return max((now - room.last_used).total_seconds(), 0) / 3600 if room.last_used else None

    @callback
    def _input_changed(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        for room in self.rooms.values():  # a long enough stay ended: in use until it ended
            if (
                event.data["entity_id"] == room.occupancy
                and old is not None
                and old.state == STATE_ON
                and new is not None
                and new.last_changed - old.last_changed >= IN_USE_AFTER
            ):
                room.last_used = new.last_changed
        if (
            event.data["entity_id"] == self.daycare
            and new is not None
            and new.state == STATE_ON
            and (old is None or old.state != STATE_ON)
        ):
            for room in self.rooms.values():  # the child left: a manual setting for them is over
                if room.room.follows_daycare:
                    room.memory.hold = None
        self.config_entry.async_create_task(self.hass, self.async_request_refresh())

    @callback
    def _service_called(self, by_nest: dict[str, RoomState], event: Event) -> None:
        """Remember who last called a climate service on a Nest; the Nest's own state update
        arrives later through Pub/Sub without that context."""
        if event.context.id == self._context.id:
            return
        origin = "automation" if event.context.parent_id and not event.context.user_id else "user"
        targets = (event.data.get(ATTR_SERVICE_DATA) or {}).get(ATTR_ENTITY_ID) or []
        for entity_id in [targets] if isinstance(targets, str) else targets:
            if room := by_nest.get(entity_id):
                room.last_call = (dt_util.now(), origin)

    @callback
    def _nest_changed(self, by_nest: dict[str, RoomState], event: Event[EventStateChangedData]) -> None:
        room = by_nest[event.data["entity_id"]]
        old, new = event.data["old_state"], event.data["new_state"]
        now = dt_util.now()
        self._track_heating(room, new, now)
        reported = new.attributes.get(ATTR_CURRENT_TEMPERATURE) if new is not None else None
        if reported is not None and (old is None or old.attributes.get(ATTR_CURRENT_TEMPERATURE) != reported):
            room.fine_at_report = self._reading_of(room.fine)
        # a setpoint someone chose only counts between two heating states: turning a Nest back on
        # brings back its old setpoint, which nobody just picked
        if old is None or new is None or old.state != HVACMode.HEAT or new.state != HVACMode.HEAT:
            self.config_entry.async_create_task(self.hass, self.async_request_refresh())
            return
        before, after = old.attributes.get(ATTR_TEMPERATURE), new.attributes.get(ATTR_TEMPERATURE)
        if after is not None and before != after:
            if self._toggling(room, after):
                pass  # our own retry, not a person: no hold made or cleared
            elif room.pending and abs(after - room.pending[0]) < 0.01:
                room.pending, room.failures, room.retry_at = None, 0, None
                room.last_command = after
            elif self._by_automation(room, now) and not self.control:
                # the interim YAML automations still run during the advisory trial: plan as if retired
                self._log(room, ("automation", after), f"자동화가 Nest를 {after:.1f}°C로 바꿈 — 제안에는 반영 안 함")
            else:
                self._manual(room, float(after), now, "자동화 변경" if self._by_automation(room, now) else "수동 변경")
            self._save()
        self.config_entry.async_create_task(self.hass, self.async_request_refresh())

    def _manual(self, room: RoomState, target: float, now: datetime, why: str) -> None:
        """A person set the Nest: keep their value until the next schedule block."""
        until = self.next_block_start(room, now)
        room.memory.hold = planner.Hold(target, until, since=now)
        room.memory.preheat_for = room.memory.early_for = None
        room.pending = None
        self._log(room, ("manual", target, until), f"{why}: Nest {target:.1f}°C — {until:%H:%M}까지 유지")

    @staticmethod
    def _by_automation(room: RoomState, now: datetime) -> bool:
        call = room.last_call
        return call is not None and call[1] == "automation" and now - call[0] < CONFIRM_WITHIN

    def next_block_start(self, room: RoomState, now: datetime) -> datetime:
        ahead = schedule.upcoming(room.room.entries, now, 24 * 7)
        return ahead[0].start if ahead else now + timedelta(days=1)

    # ---- heating hours -------------------------------------------------------------------------

    def _track_heating(self, room: RoomState, state: State | None, now: datetime) -> None:
        heating = state is not None and state.attributes.get(ATTR_HVAC_ACTION) == HVACAction.HEATING
        self._settle(room, now)
        if heating and room.heating_since is None:
            room.heating_since = now
        elif not heating:
            room.heating_since = None
        if heating and room.run_since is None:
            room.run_since = now
        elif not heating and room.run_since is not None:
            room.last_run, room.run_since = (room.run_since, now), None

    def _settle(self, room: RoomState, now: datetime) -> None:
        """Move heating time up to now into today's and this month's totals, split at midnight."""
        start = room.heating_since
        midnight = dt_util.start_of_local_day(now)
        if start is not None and start < midnight:
            self._add(room, start, midnight)
            start = midnight
        day, month = now.date().isoformat(), now.strftime("%Y-%m")
        if room.today[0] != day:
            room.today = [day, 0.0]
        if room.month[0] != month:
            room.month = [month, 0.0]
        if start is not None:
            self._add(room, start, now)
            room.heating_since = now

    @staticmethod
    def _add(room: RoomState, start: datetime, end: datetime) -> None:
        hours = max((end - start).total_seconds(), 0) / 3600
        local = dt_util.as_local(start)
        if room.today[0] == local.date().isoformat():
            room.today[1] += hours
        if room.month[0] == local.strftime("%Y-%m"):
            room.month[1] += hours

    def wants_heat(self, room: RoomState) -> bool | None:
        """Whether the plan's setpoint is above the room, i.e. the Nest would heat for it."""
        nest = self.hass.states.get(room.nest)
        temp = nest.attributes.get(ATTR_CURRENT_TEMPERATURE) if nest is not None else None
        if room.plan is None or not _number(temp):
            return None
        return float(temp) < room.plan.setpoint

    def hours_today(self, room: RoomState) -> float:
        self._settle(room, dt_util.now())
        return room.today[1]

    def cost(self, period: str) -> float | None:
        if not self.won_per_hour:
            return None
        now = dt_util.now()
        total = 0.0
        for room in self.rooms.values():
            self._settle(room, now)
            total += room.today[1] if period == "today" else room.month[1]
        return round(total * self.won_per_hour)

    # ---- calibration -----------------------------------------------------------------------------

    @callback
    def _calibrate_daily(self, _now: datetime) -> None:
        self.config_entry.async_create_background_task(self.hass, self.async_calibrate(), f"{DOMAIN}_calibrate")

    async def async_calibrate(self) -> None:
        """Re-learn every room from the last week of recorder history."""
        now = dt_util.now()
        start = now - timedelta(days=HISTORY_DAYS)
        try:
            states = await get_instance(self.hass).async_add_executor_job(
                partial(
                    history.get_significant_states,
                    self.hass,
                    start,
                    now,
                [room.nest for room in self.rooms.values()]
                + [e for room in self.rooms.values() for e in (room.fine, room.co2, *room.windows) if e]
                + [self.outdoor_entity],
                    significant_changes_only=False,
                )
            )
        except Exception as err:
            LOGGER.warning("Could not read history for calibration: %s", err)
            return
        # off the event loop: this once froze Home Assistant for a minute, long enough to lose MQTT
        for room, runs, samples, params in await self.hass.async_add_executor_job(self._learn, states, now):
            room.samples, room.params = samples, params
            LOGGER.info("Calibrated %s from %d runs: %s", room.name, runs, params)
        self._save()
        self.async_update_listeners()

    def _learn(
        self, states: dict[str, list[State]], now: datetime
    ) -> list[tuple[RoomState, int, list[dict], model.Params]]:
        """What the history says of each room: its runs found, samples and parameters (in an executor)."""
        # local times, so the learner can tell nights from days
        def series(entity_id: str | None) -> list[tuple[datetime, float]]:
            return [
                (dt_util.as_local(s.last_updated), float(s.state)) for s in states.get(entity_id, []) if _number(s.state)
            ]

        outdoor = series(self.outdoor_entity)
        learned = []
        for room in list(self.rooms.values()):
            rows = [
                (
                    dt_util.as_local(s.last_updated),
                    s.attributes.get(ATTR_HVAC_ACTION) == HVACAction.HEATING,
                    s.attributes.get(ATTR_CURRENT_TEMPERATURE),
                )
                for s in states.get(room.nest, [])
                if s.state not in OFF
            ]
            if not rows:
                continue
            fine = series(room.fine) if room.fine else None
            aired = model.fast_drops(fine, series(room.co2) if room.co2 else None)
            for window in room.windows:
                changes = [(dt_util.as_local(s.last_updated), s.state in WINDOW_OPEN) for s in states.get(window, [])]
                aired += model.window_airings(changes, now)
            found = model.extract(rows, outdoor, room.params, fine, aired)
            samples = model.merge(room.samples, found, now)
            learned.append((room, len(found), samples, model.fit(samples, now)))
        return learned

    # ---- planning and commands ------------------------------------------------------------------

    async def _async_update_data(self) -> None:
        now = dt_util.now()
        self._check_return(now)
        for room in self.rooms.values():
            try:
                await self._async_run(room, now)
            except Exception:
                LOGGER.exception("Planning %s failed", room.name)
                room.status = "error"
            try:  # apart from planning, so neither can stop the other
                self._watch(room, now)
                if room.no_heat and room.retried is None and room.toggle is None:
                    await self._async_start_toggle(room, now)
            except Exception:
                LOGGER.exception("Watching %s failed", room.name)
        self._save()

    def _watch(self, room: RoomState, now: datetime) -> None:
        """Spot a room heating without warming, and a Nest offline or refusing commands, whatever the
        control switch or a hold says."""
        nest = self.hass.states.get(room.nest)
        if nest is None or nest.state in OFF:
            room.offline_since = room.offline_since or (nest.last_changed if nest is not None else now)
            nest = None
        else:
            room.offline_since = None
        temp = nest.attributes.get(ATTR_CURRENT_TEMPERATURE) if nest is not None else None
        temp = float(temp) if _number(temp) else None
        heating = (
            nest is not None
            and nest.state == HVACMode.HEAT
            and nest.attributes.get(ATTR_HVAC_ACTION) == HVACAction.HEATING
        )
        fine = self._reading_of(room.fine)
        run = room.run = problems.follow(room.run, heating, temp, now, fine)
        aired = room.aired_until is not None and now - room.aired_until < model.AIRING_SETTLE
        if nest is not None and (nest.state != HVACMode.HEAT or nest.attributes.get(ATTR_PRESET_MODE) == PRESET_ECO):
            room.no_heat = room.retried = None  # turned off or to eco: whoever did it knows
        elif run is not None and heating and temp is not None:
            if room.no_heat is not None:
                if problems.warmed(run, temp, fine):
                    if room.retried:
                        self._log(room, ("retry_helped", room.retried), "구동기를 껐다 켠 뒤 다시 데워짐")
                    room.no_heat = room.retried = None
                    room.run = problems.follow(None, heating, temp, now, fine)  # judged afresh from here
            elif not aired and (reason := problems.no_heat(run, temp, fine, room.params.dead_time, now)):
                room.no_heat = problems.Problem("no_heat", run.start, reason)  # an open window's cold isn't it
        if room.offline_since is not None and now - room.offline_since >= problems.OFFLINE_AFTER:
            room.problem = problems.Problem(
                "offline", room.offline_since, "Nest 연결이 30분 넘게 끊겨서 일정대로 맞추지 못하고 있어요."
            )
        elif room.failures >= MAX_FAILURES:
            room.problem = problems.Problem(
                "failing", room.failing_since or now, f"Nest가 온도 변경을 계속 받지 않아요 ({MAX_FAILURES}회 실패)."
            )
        else:
            room.problem = room.no_heat

    async def _async_run(self, room: RoomState, now: datetime) -> None:
        nest = self.hass.states.get(room.nest)
        available = nest is not None and nest.state not in OFF
        temp = nest.attributes.get(ATTR_CURRENT_TEMPERATURE) if available else None  # type: ignore[union-attr]
        target = nest.attributes.get(ATTR_TEMPERATURE) if available else None  # type: ignore[union-attr]
        if available and not room.checked:
            room.checked = True
            self._track_heating(room, nest, now)
            room.fine_at_report = self._reading_of(room.fine)  # take the Nest's reading as current
            if (
                room.last_command is not None
                and target is not None
                and abs(target - room.last_command) >= 0.01
                and not self._toggling(room, target)
            ):
                self._manual(room, float(target), now, "재시작 중 수동 변경")

        away = self._is_on(self.presence)
        self.away_since = (self.away_since or now) if away else None
        hold = room.memory.hold
        if away and hold and (hold.since is None or hold.since < self.away_since):  # type: ignore[operator]
            room.memory.hold = None  # set for people who have since left: don't heat the empty house
            self._log(room, ("hold_cleared", self.away_since), f"외출 시작: 수동 {hold.target:.1f}°C 해제")
        early = (room.memory.early_for, room.memory.early_predicted)
        airing = self._airing(room, now)
        heating = available and nest.attributes.get(ATTR_HVAC_ACTION) == HVACAction.HEATING  # type: ignore[union-attr]
        room.plan = planner.plan(
            room.room,
            room.params,
            planner.Now(
                at=now,
                temp=float(temp) if _number(temp) else None,
                outdoor=self.outdoor(),
                heating=heating,
                away=away,
                daycare=self._is_on(self.daycare),
                used_ago=self._used_ago(room, now),
                airing_since=airing[0],
                aired_recently=airing[1],
                fresh=self._fresh(room, temp),
                run=(room.run_since, None) if heating and room.run_since else room.last_run,
                returning=self.return_at,
            ),
            room.memory,
            room.tolerance if room.tolerance is not None else self.tolerance,
        )
        plan = room.plan
        back = self.return_at
        if plan.reason == "preheat" and back and plan.block and plan.block.start == back and room.return_logged != back:
            room.return_logged = back
            self._log(room, ("return_preheat", back), f"귀가 예정 {back:%H:%M}에 맞춰 예열 시작: {plan.text}")
        if early[0] and room.memory.early_for != early[0]:
            self._early_stop_over(room, early[0], early[1], temp, now)
        if not available:
            room.status = "unavailable"
            return
        if nest.state != HVACMode.HEAT or nest.attributes.get(ATTR_PRESET_MODE) == PRESET_ECO:  # type: ignore[union-attr]
            room.status = "paused"  # a person turned it off or to eco; leave it alone
            room.toggle = None
            return
        if room.toggle:
            await self._async_toggle_step(room, target, now)
            return
        if plan.reason == "hold" and not (
            room.last_command is not None and target is not None and abs(target - room.last_command) < 0.01
        ):
            room.status = "hold"  # the person's value is on the Nest: hands off
            return
        if target is not None and abs(target - plan.setpoint) < 0.01:
            room.status, room.logged = "ok", None
            return
        if room.failures >= MAX_FAILURES and room.retry_at and now < room.retry_at:
            room.status = "error"
            return
        if not self.control:
            room.status = "advisory"
            self._log(
                room,
                ("advise", plan.setpoint, plan.reason),
                f"제안: Nest {_fmt(target)} → {plan.setpoint:.1f}°C — {plan.text}",
            )
            return
        await self._async_send(room, plan.setpoint, now, plan.text)

    def _early_stop_over(
        self, room: RoomState, until: datetime, predicted: float | None, temp: Any, now: datetime
    ) -> None:
        """Say how an early stop went, and learn from the night right away."""
        actual = f"{float(temp):.1f}°C" if _number(temp) else "?"
        if now < until:
            message = f"조기 종료 취소: 예상보다 빨리 식음 (지금 {actual}) — 다시 난방"
        else:
            expected = f"{predicted:.1f}°C" if predicted is not None else "?"
            message = f"조기 종료 결과: {until:%H:%M} 예상 {expected}, 실제 {actual}"
        self._log(room, ("early_over", until), message)
        self.config_entry.async_create_background_task(self.hass, self.async_calibrate(), f"{DOMAIN}_calibrate")

    def _can_send(self, room: RoomState, now: datetime, count: int = 1) -> bool:
        """Room for ``count`` more commands within the Nest rate limits we keep to."""
        while room.sent and now - room.sent[0] >= timedelta(hours=1):
            room.sent.popleft()
        recent = sum(now - t < timedelta(minutes=1) for t in room.sent)
        return len(room.sent) + count <= PER_HOUR and recent + count <= PER_MINUTE

    def _toggling(self, room: RoomState, setpoint: Any) -> bool:
        """Whether a setpoint the Nest reports is our own retry's."""
        toggle = room.toggle
        return (
            toggle is not None
            and _number(setpoint)
            and any(abs(float(setpoint) - toggle[k]) < 0.01 for k in ("below", "before"))
        )

    async def _async_start_toggle(self, room: RoomState, now: datetime) -> None:
        """Once per no_heat: shut the Nest's call for TOGGLE_FOR and give its setpoint back as it was,
        a person's hold included. A stuck actuator restarted this way on 2026-11-19."""
        nest = self.hass.states.get(room.nest)
        temp = nest.attributes.get(ATTR_CURRENT_TEMPERATURE) if nest is not None else None
        before = nest.attributes.get(ATTR_TEMPERATURE) if nest is not None else None
        if not self.control:
            self._log(room, ("retry_off", room.no_heat.since), "제어가 꺼져 있어 구동기를 껐다 켜 보지는 않음")  # type: ignore[union-attr]
            return
        if not (_number(temp) and _number(before)) or not self._can_send(room, now, 2):
            return  # tried again on the next round
        below = max(planner.setpoint_for(float(temp) - 1.0), MIN_SETPOINT)  # under the room: the call stops
        room.toggle = {"stage": "below", "below": below, "before": float(before), "at": now}
        if not await self._async_command(room, below, now):
            room.toggle = None
            return
        room.retried = now
        self._log(room, ("retry", now), f"온도가 오르지 않아 구동기를 껐다 켜 봄: Nest {below:.1f}°C로 30초, 다시 {float(before):.1f}°C")
        self.config_entry.async_on_unload(
            async_call_later(self.hass, TOGGLE_FOR.total_seconds() + 1, self._refresh_soon)
        )

    async def _async_toggle_step(self, room: RoomState, target: Any, now: datetime) -> None:
        """Carry the retry on: give the setpoint back once TOGGLE_FOR is up, until the Nest has it."""
        toggle: dict = room.toggle  # type: ignore[assignment]
        if toggle["stage"] == "below":
            if now - toggle["at"] >= TOGGLE_FOR and await self._async_command(room, toggle["before"], now):
                toggle.update(stage="restore", at=now)
        elif _number(target) and abs(float(target) - toggle["before"]) < 0.01:
            room.toggle = None
        elif now - toggle["at"] >= TOGGLE_RESEND and await self._async_command(room, toggle["before"], now):
            toggle["at"] = now

    async def _async_command(self, room: RoomState, setpoint: float, now: datetime) -> bool:
        """A retry's setpoint: sent like ours, but not taken as the plan's (no pending, no last command)."""
        if not self._can_send(room, now):
            return False
        room.sent.append(now)
        try:
            await self.hass.services.async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_TEMPERATURE,
                {ATTR_ENTITY_ID: room.nest, ATTR_TEMPERATURE: setpoint},
                blocking=True,
                context=self._context,
            )
        except HomeAssistantError as err:
            LOGGER.warning("%s: retry command failed: %s", room.name, err)
            return False
        return True

    @callback
    def _refresh_soon(self, _now: datetime) -> None:
        self.config_entry.async_create_task(self.hass, self.async_request_refresh())

    async def _async_send(self, room: RoomState, setpoint: float, now: datetime, why: str) -> bool:
        if room.pending:
            if now - room.pending[1] < CONFIRM_WITHIN:
                return False  # still waiting for the Nest to report the last one
            room.pending = None
            self._failed(room, now, "Nest가 설정을 반영하지 않음")
        if room.retry_at and now < room.retry_at:
            return False
        if not self._can_send(room, now):
            LOGGER.debug("%s: holding a command back for the Nest rate limit", room.name)
            return False
        room.sent.append(now)
        room.pending = (setpoint, now)
        try:
            await self.hass.services.async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_TEMPERATURE,
                {ATTR_ENTITY_ID: room.nest, ATTR_TEMPERATURE: setpoint},
                blocking=True,
                context=self._context,
            )
        except HomeAssistantError as err:
            room.pending = None
            self._failed(room, now, str(err))
            return False
        room.status = "ok"
        self._log(room, ("sent", setpoint, why), f"Nest {setpoint:.1f}°C — {why}")
        return True

    def _failed(self, room: RoomState, now: datetime, why: str) -> None:
        room.failures += 1
        if room.failures == 1:
            room.failing_since = now
        delay = min(timedelta(minutes=5) * 2 ** (room.failures - 1), timedelta(hours=1))
        room.retry_at = now + delay
        if room.failures >= MAX_FAILURES:
            room.status = "error"
        LOGGER.warning("%s: Nest command failed (%d): %s", room.name, room.failures, why)
        self._log(
            room,
            ("failed", room.failures),
            f"Nest 명령 실패 {room.failures}회 ({why}) — {int(delay.total_seconds() // 60)}분 뒤 다시",
        )

    # ---- entity actions ------------------------------------------------------------------------

    async def async_set_return(self, when: datetime | None, why: str = "지움") -> None:
        """A planned return set or cleared from its entities; one already past is not kept."""
        now = dt_util.now()
        if when is not None and when <= now:
            self._clear_return(f"{dt_util.as_local(when):%m월 %d일 %H:%M}은 지난 시각")
        elif when is not None:
            self.return_at = dt_util.as_local(when)
            self._log_hub(f"귀가 예정 {self.return_at:%m월 %d일 %H:%M}: 외출 중이면 그때 맞춰 방마다 데움")
        else:
            self._clear_return(why)
        self._save()
        await self.async_refresh()

    def _check_return(self, now: datetime) -> None:
        """Drop a planned return once it is over: home again, passed while home, or long overdue."""
        back = self.return_at
        if back is None:
            return
        away = self._is_on(self.presence)
        if not away and self.away_since is not None:
            self._clear_return("귀가함")
        elif not away and now >= back:
            self._clear_return("집에 있는 동안 시각이 지남")
        elif away and now >= back + RETURN_GRACE:
            self._clear_return(f"{back:%H:%M}에서 3시간이 지나도 외출 중이라 외출 온도로 돌아감")

    def _clear_return(self, why: str) -> None:
        if self.return_at is not None or "지난 시각" in why:
            self._log_hub(f"귀가 예정 지움: {why}")
        self.return_at = None
        self._save()

    def _log_hub(self, message: str) -> None:
        LOGGER.info("%s", message)
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "datetime", DOMAIN, f"{self.config_entry.entry_id}_return"
        )
        self.hass.bus.async_fire(
            EVENT_ONDOL, {"name": "온돌 난방", "message": message, "entity_id": entity_id}, context=self._context
        )

    async def async_set_control(self, on: bool) -> None:
        self.control = on
        for room in self.rooms.values():
            room.logged = None
        self._save()
        await self.async_refresh()

    async def async_user_target(self, subentry_id: str, temperature: float | None = None, preset: str | None = None) -> None:
        """A person picked a temperature or preset on our climate entity: send it now, hold it."""
        room = self.rooms[subentry_id]
        now = dt_util.now()
        target = room.room.presets[preset] if preset else float(temperature)  # type: ignore[arg-type]
        room.memory.hold = planner.Hold(target, self.next_block_start(room, now), preset, now)
        room.memory.preheat_for = room.memory.early_for = None
        room.pending = None
        sent = await self._async_send(room, planner.setpoint_for(target), now, "직접 설정")
        if not sent:
            raise HomeAssistantError(f"{room.name}: the Nest did not take the command (rate limit or error)")
        self._save()
        await self.async_refresh()

    def _log(self, room: RoomState, key: tuple, message: str) -> None:
        """One logbook line per decision, not one per evaluation."""
        if room.logged == key:
            return
        room.logged = key
        LOGGER.info("%s: %s", room.name, message)
        self.hass.bus.async_fire(
            EVENT_ONDOL,
            {"name": room.name, "message": message, "entity_id": room.entity_id},
            context=self._context,
        )


@callback
def _climate_call(data: dict[str, Any]) -> bool:
    return data.get(ATTR_DOMAIN) == CLIMATE_DOMAIN


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _when(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _number(value: Any) -> bool:
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return True


def _fmt(value: Any) -> str:
    return f"{float(value):.1f}°C" if _number(value) else "?"
