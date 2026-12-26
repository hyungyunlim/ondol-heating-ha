from datetime import datetime, timedelta, UTC
import json
import math
from pathlib import Path
import time

from custom_components.ondol.model import Params, drop_began, extract, fast_drops, fit, merge, window_airings

UTC = UTC
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "nest_room_week.json").read_text())


def test_lead_hold_and_ceiling():
    p = Params(dead_time=1.5, rise=0.2, loss=0.004)
    lead = p.lead(25.0, 26.0, 12.0)  # about 1 °C at a net 0.15 °C/h, after the dead time
    assert 1.5 + 6 < lead < 1.5 + 8
    assert p.lead(25.0, 24.0, 12.0) == 1.5  # warm enough already
    assert math.isinf(p.lead(25.0, 65.0, 12.0))  # above what the slab can hold
    hours = p.hold(26.0, 25.5, 8.0)
    assert abs(p.idle(26.0, 8.0, hours) - 25.5) < 1e-6
    assert p.hold(25.0, 25.5, 8.0) == 0.0


def test_colder_outside_rises_faster():
    p = Params(rise=0.2, rise_slope=-0.005)
    assert p.rise_at(0.0) > p.rise_at(10.0) == 0.2 > p.rise_at(15.0)


def test_learns_plausible_numbers_from_a_real_week():
    climate = [(datetime.fromisoformat(t), heating, temp) for t, heating, temp in FIXTURE["climate"]]
    outdoor = [(datetime.fromisoformat(t), value) for t, value in FIXTURE["outdoor"]]
    samples = extract(climate, outdoor, Params())
    params = fit(samples, climate[-1][0])
    # its longest run went 25.75 -> 26.25 °C in 3.8 h at 8 °C outside
    assert any(abs(s.get("slope", 0) - 0.13) < 0.02 for s in samples)
    assert 0.8 <= params.dead_time <= 1.75
    assert 0.15 <= params.rise <= 0.25
    assert 0.002 <= params.loss <= 0.007
    assert 0.0 <= params.coast <= 0.3


def simulate(dead: float, rise: float, loss: float, outdoor: float, days: int = 10):
    """Daily 18:00-02:00 runs, sampled like a Nest: a report whenever the 0.5 °C display changes."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    temp, slab, shown, reported = 23.0, 0.0, None, None
    rows = []
    for minute in range(days * 1440):
        t = start + timedelta(minutes=minute)
        on = (t.hour >= 18 or t.hour < 2) and minute >= 18 * 60
        since_on = (t.hour - 18) % 24 * 60 + t.minute
        # slab heat reaching the air: nothing for the dead time, then full; after closing it fades
        slab = 1.0 if on and since_on >= dead * 60 else (0.0 if on else slab * math.exp(-1 / 60))
        temp += (rise * slab - loss * (temp - outdoor)) / 60
        display = math.floor(temp * 2 + 0.5) / 2
        if display != shown:
            shown, reported = display, round(temp, 1)
            rows.append((t, on, reported))
        elif rows[-1][1] != on:  # a valve change carries the last reported temperature
            rows.append((t, on, reported))
    return rows, [(start, outdoor)]


def test_recovers_a_simulated_slab():
    rows, outdoor = simulate(dead=1.2, rise=0.3, loss=0.006, outdoor=0.0)
    params = fit(extract(rows, outdoor, Params(loss=0.006)), rows[-1][0])
    assert abs(params.rise - 0.3) < 0.05
    assert 0.003 < params.loss < 0.01
    assert 0.7 < params.dead_time < 1.75
    assert params.coast > 0.1


def test_recent_runs_outweigh_old_ones_and_rise_follows_outdoor():
    now = datetime(2026, 12, 31, tzinfo=UTC)

    def sample(days_ago: float, outdoor: float, rise: float) -> dict:
        return {"t": (now - timedelta(days=days_ago)).isoformat(timespec="minutes"), "outdoor": outdoor, "rise": rise}

    slow = [sample(80 + i, 10.0, 0.1) for i in range(6)] + [sample(i, 10.0, 0.3) for i in range(6)]
    fast = [sample(i, 10.0, 0.1) for i in range(6)] + [sample(80 + i, 10.0, 0.3) for i in range(6)]
    assert fit(slow, now).rise > 0.24 > 0.16 > fit(fast, now).rise

    # one run warmed by people at bedtime doesn't drag the level
    assert fit([sample(1, 10.0, 0.2), sample(2, 10.0, 0.21), sample(3, 10.0, 0.5)], now).rise < 0.21

    spread = [sample(i, 0.0, 0.3) for i in range(5)] + [sample(i, 15.0, 0.2) for i in range(5)]
    params = fit(spread, now)
    assert params.rise_slope < 0
    assert params.rise_at(0.0) > params.rise_at(15.0)


def test_merge_replaces_reread_runs_and_forgets_old_ones():
    now = datetime(2026, 12, 31, tzinfo=UTC)
    kept = [{"t": "2026-09-01T10:00+00:00", "rise": 0.1}, {"t": "2026-12-30T10:00+00:00", "rise": 0.1}]
    merged = merge(kept, [{"t": "2026-12-30T10:00+00:00", "rise": 0.2}], now)
    assert merged == [{"t": "2026-12-30T10:00+00:00", "rise": 0.2}]


def test_a_too_cold_early_stop_night_corrects_the_cooling():
    """Like 2026-10-29→30: the Nest shows one 0.5 °C step all night, a finer sensor shows -0.12 °C/h."""
    from zoneinfo import ZoneInfo

    kst = ZoneInfo("Asia/Seoul")
    day = datetime(2026, 10, 29, tzinfo=kst)
    at = lambda h, m=0: day + timedelta(hours=h, minutes=m)  # noqa: E731
    rows = [
        (at(20, 0), False, 25.8),
        (at(23, 48), True, 25.8),
        (at(24, 32), False, 25.8),
        (at(25, 52), True, 25.8),
        (at(25, 53), False, 25.8),  # early stop
        (at(28, 44), False, 25.5),
        (at(30, 24), True, 25.5),  # someone raised it by hand
        (at(31, 30), True, 25.8),
    ]
    stop = at(25, 53)
    fine = [(stop + timedelta(minutes=i), round(28.5 - 0.12 * i / 60, 1)) for i in range(0, 271)]
    outdoor = [(at(20), 9.0)]
    found = extract(rows, outdoor, Params(), fine)
    night = [s for s in found if s.get("night")]
    assert len(night) == 1 and abs(night[0]["loss"] - 0.12 / (25.8 - 9.0)) < 0.001

    days = [{"t": (day - timedelta(days=i)).isoformat(timespec="minutes"), "outdoor": 15.0, "loss": 0.002} for i in range(1, 6)]
    learned = fit(days + found, at(31))
    assert 0.0065 < learned.loss < 0.0078  # the night decides, not the five warm days
    assert fit(days, at(31)).loss < 0.004


def _minutes(start: datetime, values: list[float]) -> list[tuple[datetime, float]]:
    return [(start + timedelta(minutes=i), v) for i, v in enumerate(values)]


def test_fast_drops_spot_an_opened_window_but_not_a_night():
    start = datetime(2026, 10, 24, 10, 0, tzinfo=UTC)
    aired = [28.6] * 10 + [round(28.6 - 0.05 * i, 2) for i in range(1, 11)] + [28.1] * 20  # -0.5 °C in 10 min
    co2 = [1474.0] * 10 + [1474 - 68.3 * i for i in range(1, 11)] + [791.0] * 20  # -46 %
    drops = fast_drops(_minutes(start, aired), _minutes(start, co2))
    assert len(drops) == 1
    began, ended = drops[0]
    assert start <= began <= start + timedelta(minutes=10) and ended <= start + timedelta(minutes=25)

    night = [round(26.0 - 0.12 * i / 60, 1) for i in range(300)]  # an early-stop night
    assert fast_drops(_minutes(start, night), _minutes(start, [1150.0] * 300)) == []
    assert fast_drops(_minutes(start, aired), _minutes(start, [1150.0] * 40)) == []  # air cooled, CO₂ kept: aircon
    assert len(fast_drops(None, _minutes(start, co2))) == 1  # a room with only a CO₂ sensor


def test_fast_drops_takes_a_week_of_readings_in_its_stride():
    """2026-12-26: 11,000 Awair temperatures against 16,000 CO₂ readings took 30-odd seconds a room,
    and Home Assistant, frozen meanwhile, lost MQTT."""
    start = datetime(2026, 12, 19, tzinfo=UTC)
    fine = [(start + timedelta(seconds=55 * i), 26.0 + i % 3 / 10) for i in range(11_000)]
    co2 = [(start + timedelta(seconds=37 * i), 900.0 + i % 50) for i in range(16_000)]
    began = time.perf_counter()
    assert fast_drops(fine, co2) == []
    assert time.perf_counter() - began < 5  # 0.3 s; it was 25 s and more


def test_cold_preheats_count_on_most_of_the_gross_rise():
    """2026-11-20 12:19 at 2.5 °C: 아기방's lead for 24.6 → 25.7 came out 16.5 h, during the daycare eco
    day; at 2-4 °C its runs took 4.5 h, 안방's 1.9 h. The night-learned loss, a line towards the
    outdoor temperature, is far too big for a heated room in the cold."""
    agibang = Params(dead_time=1.3716, rise=0.269, loss=0.008)
    assert 6.8 < agibang.lead(24.6, 25.7, 2.5) < 7.0  # from 15:35, not 12:19
    assert agibang.lead(24.8, 25.7, 4.2) < 6.1  # 2026-11-19 16:05 took 4.5 h; it said 12.4
    assert agibang.lead(24.6, 25.7, -10.0) < 8  # and no hopeless 30 h lead in a hard frost
    assert 4.5 < agibang.lead(25.2, 25.7, 15.3) < 4.7  # mild weather keeps its lead (4.5 h on 11-13)
    anbang = Params(dead_time=1.237, rise=0.1685, loss=0.0009)
    assert 3.0 < anbang.lead(24.75, 25.0, 2.1) < 3.2  # a room that barely loses heat isn't hurried


def test_drop_began_dates_the_fall_not_the_window_before_it():
    """2026-11-02 업무방 (CO₂ only): the air had been sinking slowly when its window opened at 10:02;
    the airing showed as from 09:57, the whole DROP_WINDOW before the reading that tripped it."""
    start = datetime(2026, 11, 2, 0, 45, tzinfo=UTC)  # 09:45 KST, a reading a minute
    co2 = [1052, 1051, 1050, 1047, 1041, 1040, 1041, 1041, 1037, 1035, 1032, 1031, 1029, 1027, 1025, 1018, 1015, 1023]
    co2 += [1008, 963, 908, 755, 711, 695, 696, 685, 657, 606, 582, 571, 558, 552, 518, 507, 493, 488]
    series = _minutes(start, co2)
    ((began, _),) = fast_drops(None, series)
    assert began == start + timedelta(minutes=12)  # 09:57, still what learning leaves out
    assert drop_began(series, began) == start + timedelta(minutes=19)  # 10:04: a quarter of the fall gone


def test_window_airings_skip_forgotten_or_stuck_windows():
    t = datetime(2026, 10, 24, 10, 0, tzinfo=UTC)
    changes = [(t, True), (t + timedelta(minutes=30), False), (t + timedelta(hours=2), True), (t + timedelta(hours=8), False)]
    assert window_airings(changes, t + timedelta(days=1)) == [(t, t + timedelta(minutes=30))]
    assert window_airings([(t, True)], t + timedelta(hours=1)) == [(t, t + timedelta(hours=1))]  # open now


def test_an_aired_night_is_not_learned_but_a_normal_one_is():
    from zoneinfo import ZoneInfo

    day = datetime(2026, 10, 29, tzinfo=ZoneInfo("Asia/Seoul"))
    at = lambda h, m=0: day + timedelta(hours=h, minutes=m)  # noqa: E731
    rows = [(at(20), False, 25.8), (at(23), True, 25.8), (at(24), False, 25.8), (at(30, 30), True, 25.3)]
    fine = [(at(24) + timedelta(minutes=i), round(28.6 - 0.12 * i / 60, 1)) for i in range(390)]
    outdoor = [(at(20), 9.0)]
    assert any(s.get("night") for s in extract(rows, outdoor, Params(), fine))
    aired = [(at(27), at(27, 20))]  # a window opened at 03:00 for 20 minutes
    assert not any(s.get("loss") is not None for s in extract(rows, outdoor, Params(), fine, aired))


def test_a_bigger_loss_keeps_the_observed_heating_rate():
    """The net rise a run showed stays the net rise when the learned loss doubles (0.1.5 → 0.1.7 bug)."""
    now = datetime(2026, 10, 30, tzinfo=UTC)
    run = {"t": "2026-10-28T12:00+00:00", "outdoor": 8.3, "slope": 0.131, "gap": 17.7}
    night = lambda loss: {"t": "2026-10-29T16:52+00:00", "outdoor": 9.0, "loss": loss, "night": True}  # noqa: E731
    slow, fast = fit([run, night(0.0035)], now), fit([run, night(0.0071)], now)
    assert fast.loss == 0.0071
    assert abs(slow.net_rise(25.4, 10.0) - fast.net_rise(25.4, 10.0)) < 0.01
    assert fast.net_rise(25.4, 10.0) > 0.14
