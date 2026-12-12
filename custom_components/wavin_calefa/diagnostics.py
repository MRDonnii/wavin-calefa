"""Non-secret live diagnostics for heat demand and communication."""

from .const import AUTO_RETURN_DATA, AUTO_STANDBY_DATA, BRAKE_LEARNING_DATA, DEMAND_DATA, DOMAIN


async def async_get_config_entry_diagnostics(hass, entry):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    demand = hass.data.get(DEMAND_DATA, {}).get(entry.entry_id)
    standby = hass.data.get(AUTO_STANDBY_DATA, {}).get(entry.entry_id)
    auto_return = hass.data.get(AUTO_RETURN_DATA, {}).get(entry.entry_id)
    learning = hass.data.get(BRAKE_LEARNING_DATA, {}).get(entry.entry_id)
    return {
        "data": coordinator.data,
        "last_update_success": coordinator.last_update_success,
        "demand": None if demand is None else {
            "demand": demand.evaluate_demand(),
            "all_warm": demand.evaluate_all_warm(),
            "sources": demand.climate_entities,
            "sensor_rooms": demand.sensor_rooms,
            "valves": demand.valve_entities,
            "restart_delay_minutes": demand.restart_delay_minutes(),
        },
        "auto_standby": None if standby is None else {
            "active": standby.active,
            "owned": standby._engaged,
            "status": standby.status_text(False),
        },
        "auto_return": None if auto_return is None else {
            "enabled": auto_return.enabled,
            "status": auto_return.status,
            **auto_return.attributes(False),
        },
        "brake_learning": None if learning is None else {
            "enabled": learning.enabled,
            "status": learning.status,
            **learning.attributes(False),
            "learner": learning.learner.as_dict(),
        },
    }
