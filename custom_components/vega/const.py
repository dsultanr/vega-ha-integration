"""Constants for the Vega integration."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

DOMAIN = "vega"

# Bundled hold-to-confirm Lovelace card (independent of the evolute integration).
# Bump CARD_VERSION together with the JS so the cache-buster forces a reload.
CARD_VERSION = "0.3.14"
PANEL_PATH = "vega-config"
CARD_FILENAME = "vega-hold-button.js"
CARD_URL = f"/local/vega/{CARD_FILENAME}"

# Config entry keys.
CONF_PORT = "port"
CONF_PIN = "pin"
CONF_PIN2 = "pin2"
CONF_IMEI = "imei"
CONF_COMMANDS_ENABLED = "commands_enabled"  # legacy; superseded by direct_control
CONF_POLL_INTERVAL = "poll_interval"

# Onboarding / mode (two switches): proxy_mode = MITM relay + learn PIN/IMEI;
# direct_control = terminate locally and allow commands.
CONF_PROXY_MODE = "proxy_mode"
CONF_DIRECT_CONTROL = "direct_control"
CONF_UPSTREAM_HOST = "upstream_host"
CONF_UPSTREAM_PORT = "upstream_port"
CONF_LEARNED_PIN = "learned_pin"
CONF_LEARNED_IMEI = "learned_imei"
# Which sensors the periodic poll asks for. The tracker already sends most of
# them in its own records; "missing" asks only for those that did not arrive.
CONF_POLL_MODE = "poll_mode"
POLL_MODE_MISSING = "missing"
POLL_MODE_ALL = "all"
POLL_MODE_OFF = "off"
POLL_MODES = (POLL_MODE_MISSING, POLL_MODE_ALL, POLL_MODE_OFF)
DEFAULT_POLL_MODE = POLL_MODE_MISSING

# Optional "host:port" that receives a copy of the tracker's Wialon Combine
# stream. Empty (the default) = no copy. There is no built-in address: the
# owner names the server.
CONF_COMBINE_UPSTREAM = "combine_upstream"
DEFAULT_COMBINE_UPSTREAM = ""
DEFAULT_UPSTREAM_HOST = "telemetry.evassist.ru"
DEFAULT_UPSTREAM_PORT = 21124
# A fresh integration starts in learn/MITM mode (proxy on, direct off) so it
# begins collecting PIN/IMEI as soon as a tracker is pointed at it.
DEFAULT_PROXY_MODE = True
DEFAULT_DIRECT_CONTROL = False

# Defaults. The tracker's Setting 3001 server slot is re-pointed to this host:port
# by the owner. A high port avoids clashing with whatever already binds :443 on
# the host (HA runs network_mode: host).
DEFAULT_PORT = 21443
DEFAULT_PIN = "0000"
DEFAULT_PIN2 = "0000"
DEFAULT_IMEI = "000000000000000"
DEFAULT_POLL_INTERVAL = 30

# Optional downlink (HA -> tracker) packet logging to the HA event bus.
# Off by default. Each frame HA sends to the tracker — both HA's own
# (inject/direct) and cloud frames relayed through the proxy — is fired as a
# `vega_downlink` event, which the Recorder persists in homeassistant_db and
# shows in Logbook / Developer Tools -> Events. Retention follows the recorder's
# global purge_keep_days.
CONF_LOG_DOWNLINK = "log_downlink"
DEFAULT_LOG_DOWNLINK = False
# Direct mode: keep a climate start until the tracker takes it (command_queue.py). Off by default.
CONF_COMMAND_QUEUE = "command_queue"
DEFAULT_COMMAND_QUEUE = False
DOWNLINK_EVENT = "vega_downlink"

PLATFORMS = ["sensor", "binary_sensor", "button", "device_tracker", "switch"]

# Command safety (mirrors the evolute button UX).
BLOCK_OFFLINE = "Машина оффлайн"
BLOCK_IGNITION = "Зажигание включено"
# Commands refused while the ignition is on (don't start/climate a running car).
IGNITION_BLOCKED_COMMANDS = {"remote_on", "preheat", "cooling"}
COMMAND_PENDING_TIMEOUT_SECONDS = 45
COMMAND_REFRESH_DELAYS = (3, 7, 14, 25, 40)

# A session is considered live if a frame was seen within this many seconds.
ONLINE_TIMEOUT = 180

# Map decoded Vega sensor name (SENSOR_DEFS[*]["name"]) -> snapshot state_key.
# The snapshot keys deliberately match the evolute integration's keys where a
# counterpart exists, so dashboards read the same, but entities live under the
# separate ``vega`` device (see entity.py).
SENSOR_KEY_MAP = {
    "soc": "battery_percentage",
    "range_ev": "remains_mileage",
    "battery_12v": "battery_voltage",
    "odometer": "odometer",
    "outside_temp": "outside_temp",
    "inside_temp": "inboard_temp",
    "gsm_csq": "signal_level",
    "speed": "speed",
    "tracker_temp": "tracker_temp",
    "backup_battery": "backup_battery",
    "hv_battery_voltage": "hv_battery_voltage",
    "hv_battery_current": "hv_battery_current",
    "ignition": "ignition",
    "central_lock": "central_lock",
    "trunk": "trunk",
    "charger_plug": "charging_gun",
    "charging_active": "charging",
    # extra fields (mapped from Combine, matched to evolute cloud)
    "fuel_percentage": "fuel_percentage",
    "remains_mileage_fuel": "remains_mileage_fuel",
    "battery_temp": "battery_temp",
    "coolant_temp": "coolant_temp",
    "climate_target_temp": "climate_target_temp",
    "climate_fan_speed": "climate_fan_speed",
    "tracker_firmware": "tracker_firmware",
    "gnss_firmware": "gnss_firmware",
    "tracker_counter": "tracker_counter",
    **{f"vega_status_{sid}": f"vega_status_{sid}" for sid in (11, 25, 30, 109, 110, 113, 114, 115, 1241)},
    "range_fuel_2807": "range_fuel_2807",
    "gear": "gear",
    "gear_mode": "gear_mode",
    "low_beam": "low_beam",
    "seat_heater_driver": "seat_heater_driver",
    "seat_heater_passenger": "seat_heater_passenger",
    "seat_heater_rear_right": "seat_heater_rear_right",
    "climate_air_distribution": "climate_air_distribution",
    "seat_vent_driver": "seat_vent_driver",
    "seat_vent_passenger": "seat_vent_passenger",
    "steering_wheel_heater": "steering_wheel_heater",
    "inside_temp_ac": "inside_temp_ac",
    "outside_temp_ac": "outside_temp_ac",
    "door_fl": "door_fl",
    "door_fr": "door_fr",
    "door_rl": "door_rl",
    "door_rr": "door_rr",
}

# Sensor definitions: (name, unit, device_class, icon, state_key, state_class)
SENSOR_TYPES = {
    "battery_percentage": ("Battery", "%", SensorDeviceClass.BATTERY, "mdi:battery", "battery_percentage", SensorStateClass.MEASUREMENT),
    "remains_mileage": ("Remaining Range", "km", SensorDeviceClass.DISTANCE, "mdi:map-marker-distance", "remains_mileage", SensorStateClass.MEASUREMENT),
    "battery_voltage": ("12V Battery Voltage", "V", SensorDeviceClass.VOLTAGE, "mdi:car-battery", "battery_voltage", SensorStateClass.MEASUREMENT),
    "backup_battery": ("Backup Battery", "V", SensorDeviceClass.VOLTAGE, "mdi:battery-heart-variant", "backup_battery", SensorStateClass.MEASUREMENT),
    "hv_battery_voltage": ("HV Battery Voltage", "V", SensorDeviceClass.VOLTAGE, "mdi:car-battery", "hv_battery_voltage", SensorStateClass.MEASUREMENT),
    "hv_battery_current": ("HV Battery Current", "A", SensorDeviceClass.CURRENT, "mdi:current-dc", "hv_battery_current", SensorStateClass.MEASUREMENT),
    "hv_battery_power": ("HV Battery Power", "kW", SensorDeviceClass.POWER, "mdi:flash", "hv_battery_power", SensorStateClass.MEASUREMENT),
    "tracker_temp": ("Tracker Temperature", "°C", SensorDeviceClass.TEMPERATURE, "mdi:thermometer", "tracker_temp", SensorStateClass.MEASUREMENT),
    "odometer": ("Odometer", "km", SensorDeviceClass.DISTANCE, "mdi:counter", "odometer", SensorStateClass.TOTAL_INCREASING),
    "outside_temp": ("Outside Temperature", "°C", SensorDeviceClass.TEMPERATURE, "mdi:thermometer", "outside_temp", SensorStateClass.MEASUREMENT),
    "inboard_temp": ("Cabin Temperature", "°C", SensorDeviceClass.TEMPERATURE, "mdi:thermometer", "inboard_temp", SensorStateClass.MEASUREMENT),
    "battery_temp": ("Battery Temperature", "°C", SensorDeviceClass.TEMPERATURE, "mdi:thermometer", "battery_temp", SensorStateClass.MEASUREMENT),
    "coolant_temp": ("Coolant Temperature", "°C", SensorDeviceClass.TEMPERATURE, "mdi:thermometer", "coolant_temp", SensorStateClass.MEASUREMENT),
    "climate_target_temp": ("Climate Target Temperature", "°C", SensorDeviceClass.TEMPERATURE, "mdi:thermostat", "climate_target_temp", SensorStateClass.MEASUREMENT),
    "climate_fan_speed": ("Climate Fan Speed", None, None, "mdi:fan", "climate_fan_speed", SensorStateClass.MEASUREMENT),
    "tracker_firmware": ("Tracker Firmware", None, None, "mdi:memory", "tracker_firmware", None),
    "gnss_firmware": ("GNSS Firmware", None, None, "mdi:satellite-variant", "gnss_firmware", None),
    "tracker_counter": ("Tracker Counter", None, None, "mdi:counter", "tracker_counter", SensorStateClass.TOTAL_INCREASING),
    # Raw IDs whose meaning is not in the CAN matrix yet: exposed under their ID.
    **{f"vega_status_{sid}": (f"Vega Status {sid}", None, None, "mdi:information-outline", f"vega_status_{sid}", SensorStateClass.MEASUREMENT) for sid in (11, 25, 30, 109, 110, 113, 114, 115, 1241)},
    "range_fuel_2807": ("Remaining Range Fuel (2807)", "km", SensorDeviceClass.DISTANCE, "mdi:gas-station", "range_fuel_2807", SensorStateClass.MEASUREMENT),
    "gear": ("Gear Selector", None, None, "mdi:car-shift-pattern", "gear", None),
    "gear_mode": ("Gear Mode", None, None, "mdi:car-shift-pattern", "gear_mode", None),
    "seat_heater_driver": ("Driver Seat Heater", None, None, "mdi:car-seat-heater", "seat_heater_driver", SensorStateClass.MEASUREMENT),
    "seat_heater_passenger": ("Passenger Seat Heater", None, None, "mdi:car-seat-heater", "seat_heater_passenger", SensorStateClass.MEASUREMENT),
    "seat_heater_rear_right": ("Rear Right Seat Heater", None, None, "mdi:car-seat-heater", "seat_heater_rear_right", SensorStateClass.MEASUREMENT),
    "climate_air_distribution": ("Climate Air Distribution", None, None, "mdi:car-ventilation", "climate_air_distribution", None),
    "seat_vent_driver": ("Driver Seat Ventilation", None, None, "mdi:car-seat-cooler", "seat_vent_driver", SensorStateClass.MEASUREMENT),
    "seat_vent_passenger": ("Passenger Seat Ventilation", None, None, "mdi:car-seat-cooler", "seat_vent_passenger", SensorStateClass.MEASUREMENT),
    "steering_wheel_heater": ("Steering Wheel Heater", None, None, "mdi:steering", "steering_wheel_heater", SensorStateClass.MEASUREMENT),
    "inside_temp_ac": ("Cabin Temperature (A/C)", "°C", SensorDeviceClass.TEMPERATURE, "mdi:thermometer", "inside_temp_ac", SensorStateClass.MEASUREMENT),
    "outside_temp_ac": ("Outside Temperature (A/C)", "°C", SensorDeviceClass.TEMPERATURE, "mdi:thermometer", "outside_temp_ac", SensorStateClass.MEASUREMENT),
    "fuel_percentage": ("Fuel Level", "%", None, "mdi:gas-station", "fuel_percentage", SensorStateClass.MEASUREMENT),
    "remains_mileage_fuel": ("Remaining Range (Fuel)", "km", SensorDeviceClass.DISTANCE, "mdi:gas-station", "remains_mileage_fuel", SensorStateClass.MEASUREMENT),
    "signal_level": ("GSM Signal", "CSQ", None, "mdi:signal-cellular-3", "signal_level", SensorStateClass.MEASUREMENT),
    "speed": ("Speed", "km/h", SensorDeviceClass.SPEED, "mdi:speedometer", "speed", SensorStateClass.MEASUREMENT),
    "latitude": ("Latitude", "°", None, "mdi:map-marker", "latitude", SensorStateClass.MEASUREMENT),
    "longitude": ("Longitude", "°", None, "mdi:map-marker", "longitude", SensorStateClass.MEASUREMENT),
    "altitude": ("Altitude", "m", SensorDeviceClass.DISTANCE, "mdi:altimeter", "altitude", SensorStateClass.MEASUREMENT),
    "satellites": ("Satellites", None, None, "mdi:satellite-variant", "satellites", SensorStateClass.MEASUREMENT),
    "hdop": ("GPS HDOP", None, None, "mdi:signal", "hdop", SensorStateClass.MEASUREMENT),
    "course": ("Course", "°", None, "mdi:compass", "course", SensorStateClass.MEASUREMENT),
    "queued_command": ("Queued Command", None, None, "mdi:timer-sand", "queued_command", None),
    "polled_sensors": ("Polled Sensors", None, None, "mdi:playlist-check", "polled_sensors", SensorStateClass.MEASUREMENT),
    "position_time": ("Position Time", None, SensorDeviceClass.TIMESTAMP, "mdi:crosshairs-gps", "position_time", None),
    "last_online": ("Last Online", None, SensorDeviceClass.TIMESTAMP, "mdi:clock-outline", "last_online", None),
    # Onboarding diagnostics (text, no state_class).
    "imei": ("Tracker IMEI", None, None, "mdi:identifier", "learned_imei", None),
    "mode": ("Vega Mode", None, None, "mdi:cog-transfer", "mode", None),
}

# Binary sensor definitions: (name, device_class, state_key)
BINARY_SENSOR_TYPES = {
    "climate_auto": ("Climate Auto", None, "climate_auto"),
    "ignition": ("Ignition", BinarySensorDeviceClass.RUNNING, "ignition"),
    "central_lock": ("Central Lock", BinarySensorDeviceClass.LOCK, "central_lock"),
    "trunk": ("Trunk", BinarySensorDeviceClass.DOOR, "trunk"),
    "low_beam": ("Low Beam", BinarySensorDeviceClass.LIGHT, "low_beam"),
    "door_fl": ("Driver Door", BinarySensorDeviceClass.DOOR, "door_fl"),
    "door_fr": ("Passenger Door", BinarySensorDeviceClass.DOOR, "door_fr"),
    "door_rl": ("Rear Left Door", BinarySensorDeviceClass.DOOR, "door_rl"),
    "door_rr": ("Rear Right Door", BinarySensorDeviceClass.DOOR, "door_rr"),
    "charging_gun": ("Charging Gun", BinarySensorDeviceClass.PLUG, "charging_gun"),
    "charging": ("Charging", BinarySensorDeviceClass.BATTERY_CHARGING, "charging"),
    "online": ("Online", BinarySensorDeviceClass.CONNECTIVITY, "is_online"),
    "moving": ("Moving", BinarySensorDeviceClass.MOVING, "is_moving"),
    "pin_learned": ("PIN Learned", None, "pin_learned"),
    # on = the tracker is connected but leaves the sensor poll unanswered
    "poll_problem": ("Sensor Poll Problem", BinarySensorDeviceClass.PROBLEM, "poll_problem"),
    # on = the last connect to the Vega Binary proxy upstream (the cloud) succeeded
    "upstream": ("Proxy Upstream", BinarySensorDeviceClass.CONNECTIVITY, "upstream_ok"),
    # on = the last delivery of the Combine copy to the owner's server succeeded
    "combine_copy": ("Combine Copy Server", BinarySensorDeviceClass.CONNECTIVITY, "combine_copy_ok"),
}

# Buttons that exist only when the tracker's slots 5 and 6 hold the owner's own scripts
# (protocol.OPTIONAL_SLOTS). A tracker without them gets no such button, and one left by an
# earlier version is removed. Same tuple as in BUTTON_TYPES.
OPTIONAL_BUTTON_TYPES = {
    "remote_on": ("Remote On", "remote_on", "mdi:car-connected", None),
    "remote_off": ("Remote Off", "remote_off", "mdi:car-off", None),
}

# Button definitions: (name, action, icon, confirm_key).
# ``action`` indexes protocol.COMMAND_MAP; ``confirm_key`` names the snapshot key
# whose change confirms the command landed (None = no observable state).
# NOTE: the central-lock device_class on the binary sensor is LOCK, where HA
# treats on=unlocked; the confirm_key simply watches for any change.
# Slot routes are read from Setting 4001; never infer them from these names.
BUTTON_TYPES = {
    "lock": ("Lock", "lock", "mdi:lock", "central_lock"),
    "unlock": ("Unlock", "unlock", "mdi:lock-open", "central_lock"),
    "cooling": ("Cooling On", "cooling", "mdi:snowflake", None),
    "preheat": ("Preheat On", "preheat", "mdi:radiator", None),
    "horn": ("Horn", "horn", "mdi:bullhorn", None),
    "preheat_off": ("Preheat Off", "preheat_off", "mdi:radiator-off", None),
    "cooling_off": ("Cooling Off", "cooling_off", "mdi:snowflake-off", None),
}
