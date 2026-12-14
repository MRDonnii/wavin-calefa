<p align="center">
  <img src="custom_components/wavin_calefa/brand/logo.png" alt="Wavin Calefa logo" width="300">
</p>

<h1 align="center">Wavin Calefa</h1>

<p align="center">
  Local Home Assistant integration for Wavin Calefa 2 and Sentio over Modbus TCP.
</p>

<p align="center">
  <a href="https://github.com/MRDonnii/wavin-calefa/releases"><img src="https://img.shields.io/github/v/release/MRDonnii/wavin-calefa" alt="Latest release"></a>
  <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Custom-orange.svg" alt="HACS custom repository"></a>
  <a href="https://www.home-assistant.io/"><img src="https://img.shields.io/badge/Home%20Assistant-2024.8%2B-41BDF5" alt="Home Assistant 2024.8 or newer"></a>
  <img src="https://img.shields.io/badge/Cloud-Not%20required-success" alt="No cloud required">
</p>

## Features

- Fully local Modbus TCP communication with automatic port detection
- 43 operational and diagnostic sensors
- 17 fault and warning binary sensors
- 23 verified writable controls with direct readback
- Danish and English entity presentation
- Separate Home Assistant devices for system, heating, room control, and domestic hot water
- Local icon and logo assets for Home Assistant 2026.3 and newer

## Writable controls in 0.3.1

### Heating and heat curve

- Standby and vacation mode
- Vacation for central heating
- Heat-curve type: manual, floor heating, or radiator, localized for Danish installations
- Manual slope
- Parallel shift
- Minimum and maximum supply temperature
- Summer shutdown temperature
- Return-limiter mode, maximum return temperature, gain, and priority

### Room control

- Eco, comfort, and extra-comfort temperatures
- Active comfort profile with localized selectable values
- Schedule on or off
- Temporary temperature, duration, and mode

### Domestic hot water

- Operating mode
- Hot-water setpoint
- Bypass temperature
- Circulation temperature
- Vacation for domestic hot water

All writes are serialized and checked by reading the value back from the Calefa unit. Multi-register changes are rolled back if verification fails.

> [!CAUTION]
> Writable entities change the heating unit itself. Use values suitable for your installation. Available registers can vary by Calefa/Sentio model and firmware.

> [!NOTE]
> Versions 0.4.0-0.6.1 included an optional "heat call" feature that used a set of HA thermostats to force Calefa's RUM temporary-room override open when they showed demand, as a stand-in for a physical Sentio room controller. It has been removed as of 0.7.0: Calefa has no live per-room reading to modulate the CVV valve against, so engaging the override always drove it fully open regardless of how small the real deficit was - blunt, and hard on afkoling for no proportionate benefit. See CHANGELOG for details. The demand sources below still exist, purely to feed automatic standby.

## Optional: automatic standby

Puts the **whole Calefa unit into standby** once every configured thermostat/sensor-room/valve is warm enough for long enough, and releases it again the moment real demand returns or the data becomes invalid.

Three kinds of demand source can be combined:

- **Thermostats** (`climate` entities) - compared against their own current/target temperature.
- **Sensor-only rooms** - for spaces with no thermostat at all (e.g. floor heating on a plain sensor): one `sensor_entity:target` per line. The target can be a fixed temperature or an `input_number` entity, allowing a house/vacation mode to change the target live.
- **Valve/actuator entities** - for demand sources with no temperature-vs-target concept, such as a ventilation unit's water-coil after-heater: demand is signalled by the reported opening percentage crossing a configurable threshold. These are treated as best-effort - an unavailable valve sensor never blocks demand detection for everything else.

These sources are only ever read - nothing about Calefa's own regulation is written to or bypassed.

After engaging standby it confirms the unit has actually stopped heating: either the pump call, pump status and CVV valve have all settled, or the CVV valve is closed and the unit reports its heating circuit as standby. Calefa sometimes keeps the radiator pump circulating behind a closed valve. That delivers no heat, so it is shown in the status ("Standby active, pump circulating") instead of as a fault. If the heating circuit hasn't stopped after a few retries, it reports a fault rather than holding an unconfirmed standby indefinitely. If standby is ever released manually (or by something else), that's always respected; the feature only ever acts on standby it engaged itself.

### Setting it up

1. Go to **Settings > Devices & services > Wavin Calefa > Configure**.
2. Configure at least one thermostat or sensor-only room as a demand source (automatic standby needs that as its demand signal), and optionally pick AC/cooling entities that should suppress demand while actively cooling.
3. Optionally add sensor-only rooms (one `sensor_entity:target` per line, for example `sensor.bathroom_temperature:input_number.bathroom_target`) and valve/actuator entities for demand sources with no thermostat.
4. Enable automatic standby and adjust the hysteresis, debounce, and how long everything must stay warm before it engages, if the defaults don't suit your installation.

This adds a few more entities under the Calefa device:

| Entity | Purpose |
|---|---|
| Automatic standby (switch) | Pause or resume the feature at any time, independent of the setup above |
| Automatic standby status (sensor) | Human-readable current state |
| Automatic standby active (binary sensor) | On while standby is being held by the automation |
| Automatic standby fault (binary sensor) | On if the heating circuit didn't stop (valve closed, circuit in standby) within five minutes of engaging standby |
| Automatic standby data valid (binary sensor, diagnostic) | On while the configured demand sources report usable data |
| All rooms warm enough (binary sensor, diagnostic) | On while every configured room is warm enough to allow standby |

## Optional: automatic return limit

District heating companies often charge for poor cooling: the difference between the supply and return temperature at the meter. Calefa's own return limiter holds the radiator return below one fixed number. As the supply temperature varies, a fixed number is too strict on some days, so the house gets less heat than it could have had, and too loose on others.

With this feature you choose the **cooling** you want, and the integration keeps the return limit where it belongs:

- It follows the district heating supply, but only while the radiators are heating and no hot water is drawn.
- It learns how much warmer the district heating return is than the radiator return.
- If you choose your meter's total energy and total volume, it also compares with the cooling the meter really measured, hot water included, and corrects itself slowly (at most 3 °C, adjustable).
- It raises the limit only when the limiter actually holds heat back. It moves one degree at a time, up at most once an hour and down at most every half hour. On recorded winter data that is about two changes a day.

It is **off by default** and only ever changes *Max return*. Return mode must be set to Maximum.

**Your own limit is safe.** It is remembered when you turn the feature on and put back when you turn it off, when sensor readings are missing for half an hour, or when you remove the integration. If you change *Max return* by hand, the feature turns itself off and keeps your value. If Home Assistant stops, the unit carries on with the last limit, which is always inside the range you allow.

### Setting it up

1. Go to **Settings > Devices & services > Wavin Calefa > Configure**. Choose the meter's total energy and total volume if you have them.
2. Set **Wanted cooling** to what your heating company requires, plus a small margin.
3. Turn on **Automatic return limit**.

| Entity | Purpose |
|---|---|
| Automatic return limit (switch) | Turn the feature on or off |
| Wanted cooling (number) | The cooling to aim for |
| Return limit lowest / highest (numbers) | The range the limit must stay within, 35 to 46 °C by default |
| Return limit tempo (select) | Slow, Normal or Fast: how eagerly it follows |
| Return limit largest step (number) | 1 to 3 °C per change |
| Largest correction from the meter (number) | 0 to 5 °C; 0 turns the correction off |
| Quick down when the cooling is too low (switch) | Off by default. When the supply suddenly gets colder and the limit is 3 °C or more too high, it is lowered 2 °C every ten minutes instead of waiting for the calm control |
| Yearly cooling requirement (number) | Only with a meter. Your supplier's requirement for the year; 0 (default) turns it off. While the last twelve months are below it, the wanted cooling is raised |
| Largest tightening for the yearly requirement (number) | 0 to 5 °C, 2 by default: the most the yearly requirement may add to the wanted cooling |
| Cooling it steers for (sensor) | The wanted cooling plus what the yearly requirement adds right now |
| Automatic return limit status (sensor) | What it is doing and why; the numbers behind it are in the attributes |
| Calculated return limit (sensor) | The limit that fits right now, also shown while the feature is off |
| Metered cooling last day (sensor) | Only with a meter: volume-weighted cooling over at least a day |
| Metered cooling this year (sensor) | Only with a meter: the average since 1 January, or as far back as the meter's statistics go |
| Metered cooling last 12 months (sensor) | Only with a meter: the average over up to twelve months, also from the meter's statistics. This is what the yearly requirement is judged on |
| Return limit holds heat back (binary sensor) | On while the radiator return is at or above the limit |
| Heat held back last day (sensor) | Share of the heating time the limiter was holding back |
| Latest return limit change (sensor) | For example *40 → 41 °C*, with the time, the reason and the last 30 changes in the attributes |
| Return limit changes last day (sensor) | How many times the limit was moved |
| Your own return limit (sensor) | The limit that is put back when the feature is turned off |
| District heating supply average (sensor) | The supply temperature used in the calculation |
| Difference between the two returns, Correction from the meter (sensors, diagnostic) | The other parts of the calculation |

The yearly requirement only ever tightens, and only when at least four months of meter history are known. Summer usually
pulls the year down, so judging on twelve months lets the winter make up for it instead of finding out in the autumn.

A higher wanted cooling gives a lower limit and less heat on cold days. Aim for what you are billed on, not for the highest number possible.

## Optional: learn how hard the limiter brakes

*Return gain* decides how much Calefa lowers the supply for every degree the return is above the limit. If it brakes too hard, the return keeps swinging: too warm, then too cold, round and round. If it brakes too softly, the return stays above the limit. The right value differs from house to house, so this feature finds it by trying:

1. It measures how the unit runs now, for two days by default.
2. It tries a value one step weaker or stronger for as long, after letting the house settle for six hours.
3. It keeps the new value only if the result is clearly better (at least 10 %) and the cooling is not below what you want. Otherwise it goes back and tries the other way.
4. When neither way is better, it stays there and looks again after three weeks.

A trial that goes badly is stopped early. If the weather or the limit changed too much between two measurements, the result is not used. It takes some weeks of heating season to find the best value.

It is **off by default**, can be used with or without the automatic return limit, and protects your own value in the same way. Strengths are shown as positive numbers: 2.0 is a *Return gain* of -2.0.

| Entity | Purpose |
|---|---|
| Learn brake strength (switch) | Turn the learning on or off. Off puts your own value back |
| Keep the learned strength (button) | Make the best value your own, and stop learning |
| Start learning over (button) | Forget what was learned |
| Brake strength weakest / strongest (numbers) | The range it may try, 0.4 to 4.0 by default |
| Brake strength step per trial (number) | How big a change to try at a time |
| Days per trial (number) | 1 to 7 days; longer is slower but surer |
| The brake should favour (select) | Even heat, A bit of both, or Good cooling |
| Brake learning status (sensor) | What it is doing and why |
| Brake learning latest result (sensor) | The newest conclusion; all measurements are in the attributes |
| Return swing last day (sensor) | How much the radiator return goes up and down |
| Brake strength now / best found, Brake learning trial progress (sensors) | Where it is |

## Installation with HACS

1. Open HACS and select **Integrations**.
2. Open the menu and select **Custom repositories**.
3. Add `https://github.com/MRDonnii/wavin-calefa` as an **Integration**.
4. Open **Wavin Calefa**, select **Download**, and restart Home Assistant.
5. Go to **Settings > Devices & services > Add integration**, then search for **Wavin Calefa**.

[![Open your Home Assistant instance and add this repository to HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=MRDonnii&repository=wavin-calefa&category=integration)

During first-time setup, select every radiator thermostat and any other demand
source that must wake Calefa. These entity IDs belong to each Home Assistant
installation and cannot be copied through HACS. Automatic standby stays off
unless you explicitly enable it, and it cannot be enabled without a demand
source.

## Manual installation

Copy `custom_components/wavin_calefa` to the `custom_components` directory in your Home Assistant configuration, then restart Home Assistant.

## Configuration

| Setting | Description | Default |
|---|---|---|
| Name | Name shown in Home Assistant | Wavin Calefa |
| Host | Local address of the Calefa/Sentio unit | Required |
| Language | Auto, Danish, or English | Auto |
| Port | `0` scans known Modbus TCP ports and falls back to `10000-19999` automatically | 0 |
| Unit ID | Modbus unit identifier | 1 |
| Scan interval | Seconds between updates | 30 |

The options can be changed later from the integration card.

## Supported hardware

| Device | Status |
|---|---|
| Wavin Calefa 2 with Sentio controller | Tested |
| DHW-201 Calefa | Expected to work |

Some entities can be unavailable when a sensor or feature is not installed on the unit. The integration converts the documented `0x7FFF` missing-value marker to unavailable instead of showing an incorrect measurement.

## Troubleshooting

- Confirm that Home Assistant can reach the Calefa unit over the local network.
- Leave the port at `0` to use automatic detection, or enter the known Modbus TCP port.
- Confirm that the Unit ID is correct, normally `1`.
- After installing or updating through HACS, restart Home Assistant.
- If only individual entities are unavailable, the corresponding hardware feature may not be present.

## Release history

See [CHANGELOG.md](CHANGELOG.md) for all release notes.

## Links

- [Releases](https://github.com/MRDonnii/wavin-calefa/releases)
- [Issues](https://github.com/MRDonnii/wavin-calefa/issues)

## License

Starting with the version after v0.7.14, the code is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE) (SPDX: `PolyForm-Noncommercial-1.0.0`). It is free for non-commercial use: private, home and hobby use, teaching and non-profit associations. Commercial use requires written permission from the author, [MRDonnii](https://github.com/MRDonnii).
