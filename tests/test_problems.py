from datetime import datetime, timedelta

from custom_components.ondol.problems import Run, follow, no_heat, warmed

START = datetime.fromisoformat("2026-11-19T00:22:00+09:00")
DEAD = 1.37  # 아기방's dead time then


def first_flag(nest: dict[float, float], fine: dict[float, float] | None = None, hours: float = 8):
    """Heat from START with the Nest reporting ``nest`` and a finer sensor ``fine`` ({hours in: °C});
    (hours, reason) when flagged."""
    run, temp, f = None, nest[0], fine[0] if fine else None
    for i in range(int(hours * 12) + 1):
        h = i / 12
        temp = nest.get(h, temp)
        f = fine.get(h, f) if fine else None
        now = START + timedelta(hours=h)
        run = follow(run, True, temp, now, f)
        if reason := no_heat(run, temp, f, DEAD, now):
            return h, reason
    return None


def falling(start: float, per_hour: float, hours: float = 8) -> dict[float, float]:
    """A finer sensor in 0.1 °C steps, every 5 minutes."""
    return {i / 12: round(start + per_hour * i / 12, 1) for i in range(int(hours * 12) + 1)}


def test_a_room_that_falls_while_heating_is_flagged():
    """2026-11-19: 아기방's Nest called for heat from 00:21 for six hours while its actuator didn't turn;
    the Awair fell 28.6 → 27.5 and no alert came: the model expected only +0.06 °C at 2 °C outside."""
    found = first_flag({0: 25.8, 4.0: 25.2}, falling(28.6, -0.23))
    assert found is not None
    hours, reason = found
    assert DEAD + 1.5 <= hours <= DEAD + 1.5 + 0.1  # 03:14, not 06:37
    assert reason == "2시간 55분째 난방 중인데 오히려 0.7° 내려갔어요. 구동기나 단지 난방 공급을 확인해 주세요."
    assert not any(c in reason for c in "_*[`")  # plain for Telegram's Markdown


def test_without_a_finer_sensor_a_whole_nest_step_counts():
    assert first_flag({0: 25.8, 0.5: 25.7, 1.0: 25.8, 2.0: 25.7}) is None  # flickering around 25.75
    found = first_flag({0: 25.8, 1.0: 25.7, 2.0: 25.3})
    assert found is not None and found[1].startswith("2시간 55분째 난방 중인데 오히려 0.5° 내려갔어요")


def test_heating_rooms_stay_silent():
    assert first_flag({0: 25.3, 2.0: 25.8}, falling(27.6, 0.25)) is None  # an ordinary run
    # 2026-11-19 16:05 at 4 °C: slow, but up (+0.25 by 1.5 h)
    assert first_flag({0: 24.8, 4.5: 25.8}, falling(27.3, 0.1)) is None
    # the Awair wandering by its 0.1 °C step isn't a fall
    assert first_flag({0: 25.8}, {i / 12: 28.6 - 0.1 * (i % 2) for i in range(97)}) is None


def test_a_room_holding_level_on_a_cold_night_stays_silent():
    """2026-12-20 03:49 at -3 to -4 °C, 아기방 heating a little under 26 with the Nest flat at 25.3, and 23:02
    just after a preheat's peak: both flagged under 0.2 (the second waking the wife's phone at 01:54), though
    the rooms only sat at their limit. The Awair as it read at the call's start, then its lowest in every
    15 minutes: it flickers 0.1-0.3 °C, so the start alone can be 0.3 high."""
    lows = [25.7, 25.6, 25.7, 25.7, 25.7, 25.8, 25.8, 25.8, 25.7, 25.7, 25.7, 25.7, 25.7, 25.7, 25.8, 25.9, 25.8,
            25.7, 25.7, 25.7, 25.6, 25.8, 25.7]
    assert first_flag({0: 25.3}, {0: 26.0} | {(k + 1) / 4: v for k, v in enumerate(lows)}, hours=5.5) is None
    lows = [26.2, 26.2, 26.3, 26.2, 26.2, 26.3, 26.2, 26.4, 26.4, 26.4, 26.4, 26.4, 26.5, 26.5]
    assert first_flag({0: 26.0, 0.25: 25.8}, {0: 26.6} | {(k + 1) / 4: v for k, v in enumerate(lows)}, hours=3.5) is None


def test_a_dead_actuator_in_hard_frost_is_flagged_as_early():
    """At -13 °C 아기방 cools ~0.27 °C/h unheated: past 0.5 by the judging time."""
    found = first_flag({0: 25.8, 2.0: 25.3}, falling(26.3, -0.27))
    assert found is not None and found[0] <= DEAD + 1.5 + 0.1


def test_a_call_is_judged_only_after_the_dead_time_and_some():
    found = first_flag({0: 25.8}, falling(28.6, -1.0))  # falling fast from the start
    assert found is not None and found[0] == (int((DEAD + 1.5) * 12) + 1) / 12


def test_warming_again_on_either_sensor():
    run = follow(None, True, 25.2, START, 27.5)
    assert not warmed(run, 25.3, 27.7)
    assert warmed(run, 25.3, 27.8)  # the Awair up 0.3 from the low
    assert warmed(run, 25.7, None)  # or the Nest


def test_short_idles_dont_end_a_run():
    run = follow(None, True, 25.3, START)
    assert follow(run, False, 25.3, START + timedelta(minutes=5)).idle is not None
    run = follow(run, True, 25.3, START + timedelta(minutes=12))  # idled 7 minutes
    assert run.start == START and run.idle is None
    follow(run, False, 25.3, START + timedelta(minutes=20))
    run = follow(run, True, 25.2, START + timedelta(minutes=31))  # idled 11 minutes: a new run
    assert (run.start, run.temp) == (START + timedelta(minutes=31), 25.2)
    run = follow(run, True, 25.2, START + timedelta(hours=2))  # not watched for 89 minutes
    assert run.start == START + timedelta(hours=2)
    assert Run.from_dict(run.as_dict()) == run
