"""Constants for the Wavin Calefa integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "wavin_calefa"
DEMAND_DATA = f"{DOMAIN}_demand"

CONF_HOST = "host"
CONF_PORT = "port"
CONF_UNIT_ID = "unit_id"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_LANGUAGE = "language"

LANGUAGE_AUTO = "auto"
LANGUAGE_DA = "da"
LANGUAGE_EN = "en"
LANGUAGE_CHOICES = (LANGUAGE_AUTO, LANGUAGE_DA, LANGUAGE_EN)
LANGUAGE_LABELS = {
	LANGUAGE_AUTO: "Auto",
	LANGUAGE_DA: "Dansk",
	LANGUAGE_EN: "English",
}

DEFAULT_NAME = "Wavin Calefa"
DEFAULT_PORT = 0
DEFAULT_UNIT_ID = 1
DEFAULT_SCAN_INTERVAL = 30
DEFAULT_LANGUAGE = LANGUAGE_AUTO
MIN_SCAN_INTERVAL = 10

PORT_SCAN_TIMEOUT = 1.0
PORT_SCAN_CANDIDATES = (
    10223,
    10256,
    11635,
    11949,
    502,
    5020,
    5021,
    5022,
    5023,
    1502,
    10502,
    2000,
)
PORT_SCAN_RANGE_START = 10000
PORT_SCAN_RANGE_END = 19999
PORT_SCAN_RANGE_TIMEOUT = 0.25
PORT_SCAN_RANGE_CONCURRENCY = 64
PORT_SCAN_RANGE_MAX_SECONDS = 8.0

PLATFORMS = ["sensor", "binary_sensor", "number", "select", "switch", "button"]

UPDATE_INTERVAL = timedelta(seconds=DEFAULT_SCAN_INTERVAL)

# Demand detection: watches a set of existing HA thermostats/sensors/valves
# and decides whether *something* currently needs heat. This used to also
# drive a Sentio-emulation "heat call" that forced Calefa's RUM temporary-
# room override open - that mechanism has been removed (see CHANGELOG):
# Calefa has no live per-room reading to modulate against, so it always
# just drove the CVV valve fully open regardless of how small the real
# deficit was, which made it both blunt and hard on afkoling. What's left
# here is purely the shared demand signal auto_standby.py uses to decide
# when it's safe to put the whole unit into standby. Config keys keep their
# historical "heat_call_*" string values so existing installations don't
# lose their configured rooms on upgrade; only the Python-side names changed.
CONF_DEMAND_CLIMATE_ENTITIES = "heat_call_climate_entities"
CONF_DEMAND_AC_ENTITIES = "heat_call_ac_entities"
CONF_DEMAND_HYSTERESIS = "heat_call_hysteresis"
CONF_DEMAND_RESTART_DELAY_MINUTES = "heat_call_restart_delay_minutes"
# For rooms with no thermostat at all (e.g. floor heating on a plain
# sensor): one "entity_id:target_temperature" pair per line.
CONF_DEMAND_SENSOR_ROOMS = "heat_call_sensor_rooms"
# For actuator-driven demand sources with no thermostat concept, such as a
# ventilation unit's water-coil after-heater valve: demand is signalled by
# the opening percentage crossing a threshold, not a temperature vs target.
CONF_DEMAND_VALVE_ENTITIES = "heat_call_valve_entities"
CONF_DEMAND_VALVE_THRESHOLD = "heat_call_valve_threshold"

DEFAULT_DEMAND_HYSTERESIS = 0.5
DEFAULT_DEMAND_RESTART_DELAY_MINUTES = 2
DEFAULT_DEMAND_VALVE_THRESHOLD = 5.0

# Optional automatic-standby feature: shares the demand tracker's configured
# thermostats/sensor-rooms/valve entities as its demand signal, and puts the
# whole Calefa unit into standby once every one of them is warm enough for
# long enough, releasing it again the moment real demand returns. Used by
# both auto_standby.py and the existing standby switch in switch.py, so the
# register is a shared constant rather than a literal in two places.
REGISTER_STANDBY = 26

AUTO_STANDBY_DATA = f"{DOMAIN}_auto_standby"
CONF_AUTO_STANDBY_ENABLED = "auto_standby_enabled"
CONF_AUTO_STANDBY_DELAY_MINUTES = "auto_standby_delay_minutes"
DEFAULT_AUTO_STANDBY_DELAY_MINUTES = 15

# Fixed (non-configurable) pump-stop confirmation behaviour after engaging
# standby: retried this many times, this many seconds apart, before the
# feature reports a fault instead of silently holding standby unconfirmed.
# Calefa can keep the physical pump running for several minutes after demand
# and valve have closed. Allow a full five-minute overrun before reporting a
# fault, so a healthy but slow stop is not presented as an installation fault.
AUTO_STANDBY_PUMPSTOP_RETRY_COUNT = 15
AUTO_STANDBY_PUMPSTOP_RETRY_DELAY_SECONDS = 20

# Optional automatic return limit (auto_return.py) and learning of the brake
# strength (auto_brake.py). Everything is adjusted with entities; only the
# meter is an option.
AUTO_RETURN_DATA = f"{DOMAIN}_auto_return"
BRAKE_LEARNING_DATA = f"{DOMAIN}_brake_learning"
REGISTER_RETURN_LIMIT = 7716
REGISTER_RETURN_GAIN = 7717
RETURN_LIMITER_MODE_MAXIMUM = 2
CONF_RETURN_ENERGY_ENTITY = "auto_return_energy_entity"
CONF_RETURN_VOLUME_ENTITY = "auto_return_volume_entity"
# Only read once, from installations that ran 0.8.0.
CONF_RETURN_LIMIT_MIN = "auto_return_limit_min"
CONF_RETURN_LIMIT_MAX = "auto_return_limit_max"
DEFAULT_RETURN_LIMIT_MIN = 35
DEFAULT_RETURN_LIMIT_MAX = 46
DEFAULT_MIN_COOLING = 25.0
