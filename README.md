# Ondol Heating

A Home Assistant integration that runs radiant floor heating (온돌, district heating) through each
room's thermostat, planning around the slab's lag instead of reacting to it. Everything it reads
and writes is a Home Assistant entity, so it runs inside Home Assistant with no add-on.

An ondol room responds hours late: after a valve opens the air keeps drifting for 1–2 hours, then
rises slowly (about 0.1–0.2 °C/h); after it closes the slab still lifts the room for an hour and
keeps it warm for many more. A thermostat that only reacts runs all night towards a target the
slab can't reach and overshoots after it gets there. This integration:

- **Schedules** each room by week, with four presets: 편안 (comfort), 수면 (sleep), 절약 (eco: house
  occupied, room unused) and 외출 (away: house certainly empty).
- **Preheats**: starts a warmer block early by the learned dead time and rise rate, and only when
  the room would not be warm enough anyway. Below 10 °C outside it counts on at least 90 % of the
  slab's gross rise: the night-learned loss, a straight line towards the outdoor temperature, made
  6–16 h leads in the cold for runs that took 2–4.5 h. Above 10 °C the leads are as before.
- **Stops early**: before a cooler block it closes the valve as soon as the slab's stored heat will
  carry the room to the end of the block, within a tolerance (per room if needed: a child's room
  can have a tighter one). If the room then cools faster than predicted, it heats again at once
  rather than waiting until it is already too cold, and logs how each early stop turned out. A
  Nest reports only every ~0.5 °C, so a room with a finer sensor is judged by how far that sensor
  has fallen since the Nest's last report. It doesn't stop during a short heat pulse or in the
  hour or two after one (the room falls fast from a pulse's peak), and once stopped it doesn't
  heat again in the block's last dead time, since that heat would only land after the block starts.
- **Lets the slab coast**: during a long heat-up the thermostat aims 0.5 °C low, then holds the
  target once the coast has peaked.
- **Follows presence and daycare**: away on a certain-absence sensor; a child's room uses eco
  instead of comfort while a daycare sensor is on. While away nothing preheats, except a child's
  room while the child is at daycare: pickup brings someone home, so it still warms up for that
  day's next comfort block.
- **Warms up for a planned return** (귀가 예정): a date and time anyone can set from a dashboard.
  While away, every room takes it as a block start whose goal is its own schedule's preset then
  (아기방 at 23:00: 수면 26) and preheats for it with its usual lead, however far ahead, but never
  more than 24 hours early. Late, the rooms stay ready; it is cleared once the house is home, three
  hours after the time while still away, when a time already past is entered, or by its button.
- **Follows a room's occupancy** (optional sensor per room): someone in the room for 10 minutes
  turns an eco block into comfort, kept for an hour after they leave; a comfort block nobody has
  used for two hours drops to eco until someone comes back. For rooms used off schedule, such as a
  home office in the evening or at weekends.
- **Pauses for airing**: while a room's window is open (a cover or contact sensor), or its air falls
  the way an opened window makes it (0.4 °C and a quarter of the CO₂ within 15 minutes, or 40 % of
  the CO₂ for a room with only a CO₂ sensor), the thermostat is set to the 18 °C floor instead of
  heating the open window. The plan carries on underneath and resumes when the window closes or the
  air stops falling; an early stop isn't called off for the cold air, no preheat is started or
  announced from it until it has settled for an hour, and the airing plus that hour stays out of
  everything the model learns. The plan reads `환기 중 (HH:MM부터)` from when the window opened, or
  from when the air began to fall. A window open over 4 hours counts as forgotten (or a stuck
  sensor) and is ignored.
- **Respects people**: a change made at the thermostat (or in its app, or by an automation) holds
  until the next schedule block, also while the house is away (warming a room on the way home).
  A preheat for that block may raise it, never lower it. Holds from before an away end when the
  away starts. While away with nothing due, the next action says what coming home would bring.
- **Learns every room** from the thermostat's own history, every night at 04:30 and at start-up.
- **Raises problems** for notifications: a room getting colder through hours of heating, a
  thermostat offline for 30 minutes, or one refusing commands. The first time a room doesn't warm,
  it shuts the thermostat's call for 30 seconds and gives its setpoint back (a stuck actuator
  restarted that way), once.

It starts in an advisory mode that only logs what it would do.

## How it learns

Each night, and right after every early stop, it reads the last 7 days of recorder history (the
thermostat's `hvac_action` and `current_temperature`, plus the outdoor temperature) and turns every
finished heating run into a sample: dead time, rise rate, coast and idle drift. Samples are kept
for 90 days; recent ones weigh more (30-day half-life) so the model follows the season.

How fast a room cools comes from nights whenever there are any: early stops happen at night, and a
still night shows the room's own heat loss, while daytime stretches carry sun and people. An
early-stop night barely moves a Nest's 0.5 °C display, so a room can name a finer sensor (an Awair,
say) whose slope is used instead; its offset doesn't matter. The rise rate is fitted as a line
over the outdoor temperature, since district heating sends hotter water when it is colder outside.
Medians keep one run warmed by people at bedtime from dragging the numbers.

Nest thermostats only report a new temperature when their 0.5 °C display flips (25.2 ⇄ 25.3 means
the room sits at 25.25). The learner detects this and reads those reports as the flip they mark.

## Install

HACS: add this repository as a custom repository (category *Integration*), download **Ondol
Heating**, restart Home Assistant. Or copy `custom_components/ondol` into your config folder.

Then **Settings → Devices & services → Add integration → Ondol Heating**:

| Hub setting | |
|---|---|
| Nobody home (certain) | binary sensor, on only while the house is certainly empty |
| Child out (daycare) | binary sensor, on while the child is out (optional) |
| Outdoor temperature | temperature sensor |
| Comfort tolerance | how far below its target a room may be when a block starts or ends (0.5 °C) |
| Cost per room heating hour | ₩ per room-hour from a heating bill; 0 hides the cost sensors |

Add each room with **Add room**: its thermostat, the four preset temperatures (on the thermostat's
own scale, 18–30 °C), whether it follows the daycare sensor, and optionally an occupancy sensor,
a tolerance of its own, a finer temperature sensor for learning, its windows and a CO₂ sensor;
then its weekly schedule:

```text
월-금 06:30 편안, 09:30 절약, 17:00 편안, 22:30 수면
토,일 08:00 편안, 22:30 수면
```

Days are 월…일 or mon…sun, ranges (`월-금`), lists (`토,일`) or `매일`/`daily`. Presets are
편안/수면/절약/외출 or comfort/sleep/eco/away. A block lasts until the next entry, across days.

## Entities

Hub: `switch.…_control` (난방 제어: off = advisory), `sensor.…_cost_today`, `sensor.…_cost_this_month`,
`datetime.…_planned_return` (귀가 예정; attributes `preheat_starts` per room and `first_preheat`, known
while away) and `button.…_clear_planned_return` (귀가 예정 지우기).

Per room (`<room> 온돌` device):

| Entity | |
|---|---|
| `climate.<room>_ondol` | the room as planned: target, preset, the Nest setpoint it sends, the plan in words. While advisory its `hvac_action` is the plan's valve (heating when the plan's setpoint is above the room), so its history charts next to the thermostat's; with control on it is the thermostat's own. Setting a temperature or preset here goes to the thermostat at once and holds until the next block. |
| `sensor.<room>_ondol_next_action` | e.g. `20:58 예열 시작 → 22:30 수면 26.0°C` |
| `sensor.<room>_ondol_heating_today` | hours the valve was open today |
| `sensor.<room>_ondol_planned_heating` | 100 while the plan would have the valve open (judged on the real room), so advisory plans can be charted next to actual heating |
| `binary_sensor.<room>_ondol_problem` | on while the room needs a person. Attributes: `kind` (`offline`, `failing` or `no_heat`, one at a time in that order), `reason` (one plain Korean sentence, also the climate entity's `problem` attribute), `since` (when it began), `retried` (when a no_heat got its automatic retry), `room` |
| dead time, rise rate, coast, idle drift | learned model, diagnostic |

Decisions go to the logbook, one line each: `제안: Nest 27.0°C → 26.0°C — 일정 수면 26.0°C` in
advisory mode, `Nest 25.5°C — 예열: 22:30 수면 26.0°C` once it controls, plus manual changes it
noticed and any failed commands.

## Problems

Watched whatever the control switch or a hold says:

- `no_heat`: the thermostat has called for heat (idle gaps up to 10 minutes included) for the
  room's dead time plus 1.5 hours, and the room is colder than when the call began: 0.5 °C by its
  finer sensor, or a whole 0.5 °C display step by the Nest (25.7 and 25.8 flickering around 25.75
  count as the same). No model in it, so a cold night that slows heating can't hide a dead
  actuator (on 2026-11-19 it would have fired at 03:17 instead of nothing). Until 0.1.14 the finer
  sensor needed only 0.2 °C, which an Awair's flicker and a room holding level at its limit on a
  cold night reach (2026-12-20 and 12-21 at -3 °C, both false); a dead actuator in frost falls
  0.5 by the judging time anyway, in mild weather up to two hours later. Not while the room is
  aired or settling after it. With control on, the first detection shuts the call for 30 seconds
  (the Nest set 1 °C under the room) and gives back exactly what was set before, a person's hold
  included, within the rate limits; that isn't taken as a manual change, and the attribute
  `retried` says when. It clears when the room rises 0.3 °C above its lowest reading (either
  sensor), and from there the call is judged afresh, or when the thermostat is turned off or to eco.
- `offline`: the thermostat unavailable for 30 minutes, until it is back.
- `failing`: three failed commands in a row, until one is confirmed.

## Taking control

Compare a few days of advisory lines and planned heating with what the thermostats actually did,
then turn on **난방 제어**. Disable any automation that also sets these thermostats first;
otherwise each of its changes becomes a hold until the next block.

## Safety

- Never writes a setpoint below 18 °C, so a room left alone by it (or by a failure) stays warm.
- At most 2 commands a minute and 12 an hour per thermostat (Nest allows 5 and 100, shared with
  every other app). A command the thermostat doesn't confirm within 10 minutes counts as failed.
  Failures back off 5, 10, 20… minutes up to an hour; after three the room shows `error` and its
  problem sensor turns on.
- A thermostat that is off, in eco or unavailable is left alone. Unavailable presence or daycare
  sensors read as "home" and "not at daycare".

## Cost

Billing by heat (Gcal) makes cost follow delivered heat, so the estimate is room heating hours
times a price per room-hour: take a bill's heating charge and divide it by the sum of all rooms'
heating hours over the same billing period, then enter it as *Cost per room heating hour*.

## Development

```bash
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/python -m pytest
```
