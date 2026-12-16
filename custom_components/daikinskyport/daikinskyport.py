"""Python Code for Communication with the Daikin Skyport Thermostat.  This is taken mostly from pyecobee, so much credit to those contributors"""

import json
import logging
import os
import time

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException
from requests.packages.urllib3.util.retry import Retry

from .const import DAIKIN_PERCENT_MULTIPLIER

logger = logging.getLogger("daikinskyport")

# Pause between turning a One Lite schedule off and on again to clear a hold.
ONELITE_HOLD_CLEAR_SECONDS = 5

NEXT_SCHEDULE = 1


class ExpiredTokenError(Exception):
    """Raised when Daikin Skyport API returns a code indicating expired credentials."""

    pass


def config_from_file(filename, config=None):
    """Small configuration file management function"""
    if config:
        # We're writing configuration
        try:
            with open(filename, "w") as fdesc:
                fdesc.write(json.dumps(config))
        except IOError as error:
            logger.exception(error)
            return False
        return True
    else:
        # We're reading config
        if os.path.isfile(filename):
            try:
                with open(filename, "r") as fdesc:
                    return json.loads(fdesc.read())
            except IOError:
                return False
        else:
            return {}


class DaikinSkyport(object):
    """Class for storing Daikin Skyport Thermostats and Sensors"""

    def __init__(
        self, config_filename=None, user_email=None, user_password=None, config=None
    ):
        self.thermostats = list()
        self.thermostatlist = list()
        self.authenticated = False
        self.skip_next = False

        if config is None:
            self.file_based_config = True
            if config_filename is None:
                if (user_email is None) or (user_password is None):
                    logger.error("Error. No user email or password was supplied.")
                    return
                jsonconfig = {"EMAIL": user_email, "PASSWORD": user_password}
                config_filename = "daikinskyport.conf"
                config_from_file(config_filename, jsonconfig)
            config = config_from_file(config_filename)
        else:
            self.file_based_config = False
        if "EMAIL" in config:
            self.user_email = config["EMAIL"]
        else:
            logger.error("Email missing from config.")
        if "PASSWORD" in config:  # PASSWORD is only needed during first login
            self.user_password = config["PASSWORD"]

        if "ACCESS_TOKEN" in config:
            self.access_token = config["ACCESS_TOKEN"]
        else:
            self.access_token = ""

        if "REFRESH_TOKEN" in config:
            self.refresh_token = config["REFRESH_TOKEN"]
        else:
            self.refresh_token = ""

    def request_tokens(self):
        """Method to request API tokens from skyport"""
        url = "https://api.daikinskyport.com/users/auth/login"
        header = {"Accept": "application/json", "Content-Type": "application/json"}
        data = {"email": self.user_email, "password": self.user_password}
        try:
            request = requests.post(url, headers=header, json=data, timeout=(5, 30))
        except RequestException as e:
            logger.error(
                "Error connecting to Daikin Skyport.  Possible connectivity outage."
                "Could not request token. %s",
                e,
            )
            return False
        if request.status_code == requests.codes.ok:
            json_data = request.json()
            self.access_token = json_data["accessToken"]
            self.refresh_token = json_data["refreshToken"]
            if self.refresh_token is None:
                logger.error("Auth did not return a refresh token.")
            else:
                if self.file_based_config:
                    self.write_tokens_to_file()
                return json_data
        else:
            logger.error(
                "Error while requesting tokens from daikinskyport.com."
                " Status code: %s Message: %s",
                request.status_code,
                request.text,
            )
            return False

    def refresh_tokens(self):
        """Method to refresh API tokens from daikinskyport.com"""
        url = "https://api.daikinskyport.com/users/auth/token"
        header = {"Accept": "application/json", "Content-Type": "application/json"}
        data = {"email": self.user_email, "refreshToken": self.refresh_token}
        request = requests.post(url, headers=header, json=data, timeout=(5, 30))
        if request.status_code == requests.codes.ok:
            json_data = request.json()
            self.access_token = json_data["accessToken"]
            if self.file_based_config:
                self.write_tokens_to_file()
            return True
        else:
            logger.warn(
                "Could not refresh tokens, Trying to re-request. Status code: %s Message: %s ",
                request.status_code,
                request.text,
            )
            result = self.request_tokens()

            return result

    def get_thermostats(self):
        """Set self.thermostats to a json list of thermostats from daikinskyport.com"""
        url = "https://api.daikinskyport.com/devices"
        header = {
            "Content-Type": "application/json;charset=UTF-8",
            "Authorization": "Bearer " + self.access_token,
        }
        retry_strategy = Retry(total=8, backoff_factor=0.1)
        adapter = HTTPAdapter(max_retries=retry_strategy)
        http = requests.Session()
        http.mount("https://", adapter)
        http.mount("http://", adapter)

        try:
            request = http.get(url, headers=header, timeout=(5, 30))
        except RequestException as e:
            logger.warn(
                "Error connecting to Daikin Skyport.  Possible connectivity outage: %s",
                e,
            )
            return None
        if request.status_code == requests.codes.ok:
            self.authenticated = True
            self.thermostatlist = request.json()

            for thermostat in self.thermostatlist:
                overwrite = False
                thermostat_info = self.get_thermostat_info(thermostat["id"])
                if thermostat_info is None:
                    continue
                thermostat_info["name"] = thermostat["name"]
                thermostat_info["id"] = thermostat["id"]
                thermostat_info["model"] = thermostat["model"]
                self._normalise_thermostat(thermostat_info)
                for index in range(len(self.thermostats)):
                    if thermostat["id"] == self.thermostats[index]["id"]:
                        overwrite = True

                        if "delayed_reset_timestamp" in self.thermostats[index]:
                            thermostat_info["delayed_reset_timestamp"] = (
                                self.thermostats[index]["delayed_reset_timestamp"]
                            )

                        self.thermostats[index] = thermostat_info
                if not overwrite:
                    thermostat_info["delayed_reset_timestamp"] = None
                    self.thermostats.append(thermostat_info)

            return self.thermostats
        else:
            self.authenticated = False
            logger.debug(
                "Error connecting to Daikin Skyport while attempting to get "
                "thermostat data. Status code: %s Message: %s",
                request.status_code,
                request.text,
            )
            raise ExpiredTokenError("Daikin Skyport token expired")

    @staticmethod
    def _normalise_thermostat(thermostat):
        """Expose One Lite (D2271) data through the established Skyport schema.

        Daikin's One Lite API uses different names for the same live values.
        Keep the original values intact and add only the aliases consumed by the
        platforms.  The private marker is also used to select safe write keys.
        """
        # A normalized One Lite dictionary already has cspActive.  Use its
        # native coolSP field (or its existing marker), not cspActive, for
        # schema detection so a later refresh cannot reclassify it as One+.
        if thermostat.get("_daikin_schema") != "onelite" and "coolSP" not in thermostat:
            thermostat["_daikin_schema"] = "skyport"
            return thermostat

        thermostat["_daikin_schema"] = "onelite"
        aliases = {
            "cspActive": "coolSP",
            "hspActive": "heatSP",
            "cspHome": "coolSP",
            "hspHome": "heatSP",
            "tempIndoor": "spaceTemp",
            "humIndoor": "spaceHum",
            "equipmentStatus": "eqStatus",
            "geofencingAway": "away",
            "schedEnabled": "progOn",
            "statFirmware": "firmwareVersion",
            "nightModeEnabled": "nightDimmer",
            "displayLockPIN": "security",
            "alertMediaAirFilterDays": "filterDaysRun",
        }
        for canonical, native in aliases.items():
            if native in thermostat:
                thermostat[canonical] = thermostat[native]

        # One Lite reports a boolean fan status, not fan-circulate controls.
        thermostat.setdefault("fanCirculate", 0)
        thermostat.setdefault("fanCirculateSpeed", 0)
        thermostat.setdefault("schedOverrideDuration", 0)
        # The One Lite has no separate hold or override state: a setpoint change
        # while the schedule is on only edits the running period (see
        # Thermostat._onelite_hold_active), so schedOverride stays 0.
        thermostat.setdefault("schedOverride", 0)
        return thermostat

    def _is_onelite(self, index):
        return self.thermostats[index].get("_daikin_schema") == "onelite"

    def get_thermostat_info(self, deviceid):
        """Retrieve the device info for the specific device"""
        url = "https://api.daikinskyport.com/deviceData/" + deviceid
        header = {
            "Content-Type": "application/json;charset=UTF-8",
            "Authorization": "Bearer " + self.access_token,
        }
        retry_strategy = Retry(total=8, backoff_factor=0.1)
        adapter = HTTPAdapter(max_retries=retry_strategy)
        http = requests.Session()
        http.mount("https://", adapter)
        http.mount("http://", adapter)

        try:
            request = http.get(url, headers=header, timeout=(5, 30))
            request.raise_for_status()
        except requests.exceptions.HTTPError as e:
            if (
                e.response.status_code == 400
                and e.response.json().get("message") == "DeviceOfflineException"
            ):
                logger.warn("Device is offline: %s", deviceid)
                self.authenticated = True
                return None
            else:
                self.authenticated = False
            logger.debug(
                "Error connecting to Daikin Skyport while attempting to get "
                "thermostat data. Status code: %s Message: %s",
                request.status_code,
                request.text,
            )
            raise ExpiredTokenError("Daikin Skyport token expired")
        if request.status_code == requests.codes.ok:
            self.authenticated = True
            return request.json()
        else:
            self.authenticated = False
            logger.debug(
                "Error connecting to Daikin Skyport while attempting to get "
                "thermostat data. Status code: %s Message: %s",
                request.status_code,
                request.text,
            )
            raise ExpiredTokenError("Daikin Skyport token expired")

    def get_thermostat(self, index):
        """Return a single thermostat based on index"""
        return self.thermostats[index]

    def get_sensors(self, index):
        """Return sensors based on index"""
        sensors = list()
        thermostat = self.thermostats[index]
        name = thermostat["name"]
        if "tempOutdoor" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor",
                    "value": thermostat["tempOutdoor"],
                    "type": "temperature",
                }
            )
        elif "oduOutdoorTemp" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor",
                    "value": thermostat["oduOutdoorTemp"],
                    "type": "temperature",
                }
            )
        if "humOutdoor" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor",
                    "value": thermostat["humOutdoor"],
                    "type": "humidity",
                }
            )
        if "ctOutdoorFanRequestedDemandPercentage" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor fan",
                    "value": round(
                        thermostat["ctOutdoorFanRequestedDemandPercentage"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "demand",
                }
            )
        if "ctOutdoorHeatRequestedDemand" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor heat pump",
                    "value": round(
                        thermostat["ctOutdoorHeatRequestedDemand"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "demand",
                }
            )
        if "ctOutdoorCoolRequestedDemand" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor cooling",
                    "value": round(
                        thermostat["ctOutdoorCoolRequestedDemand"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "demand",
                }
            )
        if "ctOutdoorPower" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor",
                    "value": thermostat["ctOutdoorPower"] * 10,
                    "type": "power",
                }
            )
        if "ctOutdoorFrequencyInPercent" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor",
                    "value": round(
                        thermostat["ctOutdoorFrequencyInPercent"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "frequency_percent",
                }
            )
        if "tempIndoor" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor",
                    "value": thermostat["tempIndoor"],
                    "type": "temperature",
                }
            )
        if "humIndoor" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor",
                    "value": thermostat["humIndoor"],
                    "type": "humidity",
                }
            )
        if "ctIFCFanRequestedDemandPercent" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor fan",
                    "value": round(
                        thermostat["ctIFCFanRequestedDemandPercent"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "demand",
                }
            )
        if "ctIFCCurrentFanActualStatus" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor fan",
                    "value": round(
                        thermostat["ctIFCCurrentFanActualStatus"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "actual_status",
                }
            )
        if "ctIFCCoolRequestedDemandPercent" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor cooling",
                    "value": round(
                        thermostat["ctIFCCoolRequestedDemandPercent"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "demand",
                }
            )
        if "ctIFCCurrentCoolActualStatus" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor cooling",
                    "value": round(
                        thermostat["ctIFCCurrentCoolActualStatus"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "actual_status",
                }
            )
        if "ctIFCHeatRequestedDemandPercent" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor furnace",
                    "value": round(
                        thermostat["ctIFCHeatRequestedDemandPercent"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "demand",
                }
            )
        if "ctIFCCurrentHeatActualStatus" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor furnace",
                    "value": round(
                        thermostat["ctIFCCurrentHeatActualStatus"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "actual_status",
                }
            )
        if "ctIFCHumRequestedDemandPercent" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor humidifier",
                    "value": round(
                        thermostat["ctIFCHumRequestedDemandPercent"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "demand",
                }
            )
        if "ctIFCDehumRequestedDemandPercent" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor dehumidifier",
                    "value": round(
                        thermostat["ctIFCDehumRequestedDemandPercent"]
                        / DAIKIN_PERCENT_MULTIPLIER,
                        1,
                    ),
                    "type": "demand",
                }
            )
        if "ctOutdoorAirTemperature" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Outdoor air",
                    "value": round(
                        ((thermostat["ctOutdoorAirTemperature"] / 10) - 32) * 5 / 9, 1
                    ),
                    "type": "temperature",
                }
            )
        if "ctIFCIndoorBlowerAirflow" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor furnace blower",
                    "value": thermostat["ctIFCIndoorBlowerAirflow"],
                    "type": "airflow",
                }
            )
        if "ctAHCurrentIndoorAirflow" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor air handler blower",
                    "value": thermostat["ctAHCurrentIndoorAirflow"],
                    "type": "airflow",
                }
            )

        """ if equipment is idle, set power to zero rather than accept bogus data """
        if thermostat.get("equipmentStatus") == 5:
            sensors.append({"name": f"{name} Indoor", "value": 0, "type": "power"})
        elif "ctIndoorPower" in thermostat:
            sensors.append(
                {
                    "name": f"{name} Indoor",
                    "value": thermostat["ctIndoorPower"],
                    "type": "power",
                }
            )

        if self.thermostats[index].get("aqOutdoorAvailable", False):
            sensors.append(
                {
                    "name": f"{name} Outdoor",
                    "value": thermostat["aqOutdoorParticles"],
                    "type": "particle",
                }
            )
            sensors.append(
                {
                    "name": f"{name} Outdoor",
                    "value": thermostat["aqOutdoorValue"],
                    "type": "score",
                }
            )
            sensors.append(
                {
                    "name": f"{name} Outdoor",
                    "value": round(thermostat["aqOutdoorOzone"] * 1.96),
                    "type": "ozone",
                }
            )
        if self.thermostats[index].get("aqIndoorAvailable", False):
            sensors.append(
                {
                    "name": f"{name} Indoor",
                    "value": thermostat["aqIndoorParticlesValue"],
                    "type": "particle",
                }
            )
            sensors.append(
                {
                    "name": f"{name} Indoor",
                    "value": thermostat["aqIndoorValue"],
                    "type": "score",
                }
            )
            sensors.append(
                {
                    "name": f"{name} Indoor",
                    "value": thermostat["aqIndoorVOCValue"],
                    "type": "VOC",
                }
            )

        fault_sensors = [
            ("ctAHCriticalFault", "Air Handler Critical Fault"),
            ("ctAHMinorFault", "Air Handler Minor Fault"),
            ("ctEEVCoilCriticalFault", "EEV Coil Critical Fault"),
            ("ctEEVCoilMinorFault", "EEV Coil Minor Fault"),
            ("ctIFCCriticalFault", "Indoor Furnace Critical Fault"),
            ("ctIFCMinorFault", "Indoor Furnace Minor Fault"),
            ("ctOutdoorCriticalFault", "Outdoor Critical Fault"),
            ("ctOutdoorMinorFault", "Outdoor Minor Fault"),
            ("ctStatCriticalFault", "Thermostat Critical Fault"),
            ("ctStatMinorFault", "Thermostat Minor Fault"),
        ]

        for fault_key, fault_name in fault_sensors:
            if fault_key in thermostat:
                sensors.append(
                    {
                        "name": f"{name} {fault_name}",
                        "value": thermostat[fault_key],
                        "type": "fault_code",
                    }
                )

        return sensors

    def write_tokens_to_file(self):
        """Write api tokens to a file"""
        config = dict()
        config["ACCESS_TOKEN"] = self.access_token
        config["REFRESH_TOKEN"] = self.refresh_token
        config["EMAIL"] = self.user_email
        if self.file_based_config:
            config_from_file(self.config_filename, config)
        else:
            self.config = config

    def update(self):
        """Get new thermostat data from daikin skyport"""
        if self.skip_next:
            logger.debug("Skipping update due to setting change")
            self.skip_next = False
            return

        result = self.get_thermostats()
        self.check_and_perform_delayed_resets()

        return result

    def make_request(self, index, body, log_msg_action, *, retry_count=0):
        self.skip_next = True
        deviceID = self.thermostats[index]["id"]
        url = "https://api.daikinskyport.com/deviceData/" + deviceID
        header = {
            "Content-Type": "application/json;charset=UTF-8",
            "Authorization": "Bearer " + self.access_token,
        }
        logger.debug(
            "Make Request: %s, Device: %s, Body: %s", log_msg_action, deviceID, body
        )
        retry_strategy = Retry(
            total=8,
            backoff_factor=0.1,
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        http = requests.Session()
        http.mount("https://", adapter)
        http.mount("http://", adapter)

        try:
            request = http.put(url, headers=header, json=body)
        except RequestException as e:
            logger.warn(
                "Error connecting to Daikin Skyport.  Possible connectivity outage: %s",
                e,
            )
            return None
        if request.status_code == requests.codes.ok:
            return request
        elif (
            request.status_code == 401
            and retry_count == 0
            and request.json()["error"] == "authorization_expired"
        ):
            if self.refresh_tokens():
                return self.make_request(
                    body, deviceID, log_msg_action, retry_count=retry_count + 1
                )
        else:
            logger.warn(
                "Error fetching data from Daikin Skyport while attempting to %s: %s",
                log_msg_action,
                request.json(),
            )
            return None

    def set_hvac_mode(self, index, hvac_mode):
        """possible modes are DAIKIN_HVAC_MODE_{OFF,HEAT,COOL,AUTO,AUXHEAT}"""
        body = {"mode": hvac_mode}
        log_msg_action = "set HVAC mode"
        self.thermostats[index]["mode"] = hvac_mode
        return self.make_request(index, body, log_msg_action)

    def set_thermostat_schedule(
        self, index, prefix, start, enable, label, heating, cooling
    ):
        """Schedule to set the thermostat.
        prefix is the beginning of the JSON key to modify.  It consists of "sched" + [Mon,Tue,Wed,Thu,Fri,Sat,Sun] + "Part" + [1:6] (ex. schedMonPart1)
        start is the beginning of the schedule.  It is an integer value where every 15 minutes from 00:00 is 1 (each hour = 4)
        enable is a boolean to set whether the schedule part is active or not
        label is a name for the part (ex. wakeup, work, etc.)
        heating is the heating set point for the part
        cooling is the cooling set point for the part"""
        if self._is_onelite(index):
            logger.warning("Setting a schedule is not supported on the One Lite")
            return None
        body = {
            prefix + "Time": start,
            prefix + "Enabled": enable,
            prefix + "Label": label,
            prefix + "hsp": heating,
            prefix + "csp": cooling,
        }

        log_msg_action = "set thermostat schedule"
        return self.make_request(index, body, log_msg_action)

    def set_fan_mode(self, index, fan_mode):
        """Set fan mode. Values: auto (0), schedule (2), on (1)"""
        if self._is_onelite(index):
            logger.warning("Fan circulation is not supported on the One Lite")
            return None

        # Map fan modes to P1P2 switch values
        FAN_MODE_TO_SW = {0: 2, 1: 1}
        switch_value = FAN_MODE_TO_SW.get(fan_mode, 15)

        body = {
            "fanCirculate": fan_mode,
            "P1P2FieldSettingModeNumber": 12,
            "P1P2FieldSettingUnitNumChangeRequest": True,
            "P1P2SentFieldSettingSW3": switch_value,
            "P1P2SentFieldSettingSW6": switch_value,
        }

        log_msg_action = "set fan mode"
        self.thermostats[index]["fanCirculate"] = fan_mode

        # Send initial request
        result = self.make_request(index, body, log_msg_action)

        # Send delayed reset request
        if result and result.status_code == requests.codes.ok:
            # Mark this thermostat for delayed reset
            # The coordinator will handle the actual reset after 15 seconds
            self.thermostats[index]["delayed_reset_timestamp"] = time.time()
            logger.debug("Fan mode set successfully, marked for delayed reset")

        return result

    def check_and_perform_delayed_resets(self):
        """Check if any thermostats need delayed resets and perform them."""
        current_time = time.time()

        for index, thermostat in enumerate(self.thermostats):
            if thermostat.get("delayed_reset_timestamp"):
                # Check if 15 seconds have passed
                if current_time - thermostat["delayed_reset_timestamp"] >= 15:
                    logger.debug(f"Performing delayed reset for thermostat {index}")

                    # Perform the delayed reset
                    reset_body = {
                        "P1P2FieldSettingModeNumber": 0,
                        "P1P2FieldSettingUnitNumChangeRequest": False,
                        "P1P2SentFieldSettingSW3": 15,
                        "P1P2SentFieldSettingSW6": 15,
                    }

                    reset_log_msg = "reset P1P2 fields"
                    self.make_request(index, reset_body, reset_log_msg)

                    # Clear the delayed reset
                    thermostat["delayed_reset_timestamp"] = None

    def set_fan_speed(self, index, fan_speed):
        """Set fan speed. Values: low (0), medium (1), high (2)"""
        if self._is_onelite(index):
            logger.warning("Fan circulation is not supported on the One Lite")
            return None
        body = {"fanCirculateSpeed": fan_speed}
        log_msg_action = "set fan speed"
        self.thermostats[index]["fanCirculateSpeed"] = fan_speed
        return self.make_request(index, body, log_msg_action)

    def set_fan_clean(self, index, active):
        """Enable/disable fan clean mode.  This runs the fan at high speed to clear out the air.
        active values are true/false"""
        body = {"oneCleanFanActive": active}
        log_msg_action = "set fan clean mode"
        return self.make_request(index, body, log_msg_action)

    def set_dual_fuel_efficiency(self, index, active):
        """Enable/disable dual fuel efficiency mode.  This disables the use of aux heat above -5.5C/22F.
        active values are true/false"""
        body = {"ctDualFuelFurnaceLockoutEnable": active}
        log_msg_action = "set dual fuel efficiency mode"
        return self.make_request(index, body, log_msg_action)

    def set_temp_hold(self, index, cool_temp=None, heat_temp=None, hold_duration=None):
        """Set a temporary hold"""
        if self._is_onelite(index):
            if cool_temp is None:
                cool_temp = self.thermostats[index]["coolSP"]
            if heat_temp is None:
                heat_temp = self.thermostats[index]["heatSP"]
            # With the schedule on, writing the setpoints only changes the running
            # schedule period (a one-period hold, like the Skyport app).  With the
            # schedule off, turn it on first so the change is a hold, not Manual.
            if not self.thermostats[index].get("progOn"):
                self.thermostats[index]["progOn"] = 1
                self.make_request(index, {"progOn": 1}, "turn on One Lite schedule")
            body = {"heatSP": round(heat_temp, 1), "coolSP": round(cool_temp, 1)}
            self.thermostats[index]["heatSP"] = body["heatSP"]
            self.thermostats[index]["coolSP"] = body["coolSP"]
            self._normalise_thermostat(self.thermostats[index])
            return self.make_request(index, body, "set One Lite setpoints")
        if hold_duration is None:
            hold_duration = self.thermostats[index]["schedOverrideDuration"]
        if cool_temp is None:
            cool_temp = self.thermostats[index]["cspHome"]
        if heat_temp is None:
            heat_temp = self.thermostats[index]["hspHome"]
        body = {
            "hspHome": round(heat_temp, 1),
            "cspHome": round(cool_temp, 1),
            "schedOverride": 1,
            "schedOverrideDuration": hold_duration,
        }
        log_msg_action = "set hold temp"
        self.thermostats[index]["hspHome"] = round(heat_temp, 1)
        self.thermostats[index]["cspHome"] = round(cool_temp, 1)
        self.thermostats[index]["schedOverride"] = 1
        self.thermostats[index]["schedOverrideDuration"] = hold_duration
        return self.make_request(index, body, log_msg_action)

    def set_permanent_hold(self, index, cool_temp=None, heat_temp=None):
        """Set a climate hold - ie enable/disable schedule.
        active values are true/false
        hold_duration is NEXT_SCHEDULE"""
        if self._is_onelite(index):
            # Manual on the One Lite is simply the schedule off (progOn 0) with the
            # given setpoints.
            if cool_temp is None:
                cool_temp = self.thermostats[index]["coolSP"]
            if heat_temp is None:
                heat_temp = self.thermostats[index]["heatSP"]
            body = {
                "progOn": 0,
                "heatSP": round(heat_temp, 1),
                "coolSP": round(cool_temp, 1),
            }
            self.thermostats[index].update(body)
            self._normalise_thermostat(self.thermostats[index])
            return self.make_request(index, body, "set One Lite manual mode")
        if cool_temp is None:
            cool_temp = self.thermostats[index]["cspHome"]
        if heat_temp is None:
            heat_temp = self.thermostats[index]["hspHome"]
        body = {
            "hspHome": round(heat_temp, 1),
            "cspHome": round(cool_temp, 1),
            "schedOverride": 0,
            "schedEnabled": False,
        }
        log_msg_action = "set permanent hold"
        self.thermostats[index]["hspHome"] = round(heat_temp, 1)
        self.thermostats[index]["cspHome"] = round(cool_temp, 1)
        self.thermostats[index]["schedOverride"] = 0
        self.thermostats[index]["schedEnabled"] = False
        return self.make_request(index, body, log_msg_action)

    def set_away(self, index, mode, heat_temp=None, cool_temp=None):
        """Enable/Disable the away setting and optionally set the away temps"""
        if self._is_onelite(index):
            body = {"away": mode}
            self.thermostats[index]["away"] = mode
            self._normalise_thermostat(self.thermostats[index])
            return self.make_request(index, body, "set One Lite away mode")
        if heat_temp is None:
            heat_temp = round(self.thermostats[index]["hspAway"], 1)
        if cool_temp is None:
            cool_temp = round(self.thermostats[index]["cspAway"], 1)
        body = {"geofencingAway": mode, "hspAway": heat_temp, "cspAway": cool_temp}

        log_msg_action = "set away mode"
        self.thermostats[index]["geofencingAway"] = mode
        self.thermostats[index]["hspAway"] = heat_temp
        self.thermostats[index]["cspAway"] = cool_temp
        return self.make_request(index, body, log_msg_action)

    def resume_program(self, index, clear_hold=False):
        """Resume currently scheduled program"""
        if self._is_onelite(index):
            if clear_hold:
                # A One Lite hold is only edited setpoints on the running period,
                # so "schedule on" leaves it.  Turning the schedule off and back
                # on reloads the scheduled setpoints and mode.
                self.make_request(index, {"progOn": 0}, "clear One Lite hold")
                time.sleep(ONELITE_HOLD_CLEAR_SECONDS)
            body = {"progOn": 1, "away": False}
            self.thermostats[index]["progOn"] = 1
            self.thermostats[index]["away"] = False
            self._normalise_thermostat(self.thermostats[index])
            return self.make_request(index, body, "resume One Lite program")
        body = {"schedEnabled": True, "schedOverride": 0, "geofencingAway": False}
        self.thermostats[index]["schedEnabled"] = True
        self.thermostats[index]["schedOverride"] = 0
        self.thermostats[index]["geofencingAway"] = False

        log_msg_action = "resume program"
        return self.make_request(index, body, log_msg_action)

    def set_fan_schedule(self, index, start, stop, interval, speed):
        """Schedule to run the fan.
        start_time is the beginning of the schedule per day.  It is an integer value where every 15 minutes from 00:00 is 1 (each hour = 4)
        end_time is the end of the schedule each day.  Values are same as start_time
        interval is the run time per hour of the schedule. Options are on the full time (0), 5mins (1), 15mins (2), 30mins (3), and 45mins (4)
        speed is low (0) medium (1) or high (2)"""
        if self._is_onelite(index):
            logger.warning("Fan circulation is not supported on the One Lite")
            return None
        body = {
            "fanCirculateStart": start,
            "fanCirculateStop": stop,
            "fanCirculateDuration": interval,
            "fanCirculateSpeed": speed,
        }

        log_msg_action = "set fan schedule"
        return self.make_request(index, body, log_msg_action)

    def set_night_mode(self, index, start, stop, enable):
        """Set the night mode parameters"""
        if self._is_onelite(index):
            logger.warning(
                "Night mode is set on the One Lite thermostat itself, not through HA"
            )
            return None
        body = {
            "nightModeStart": start,
            "nightModeStop": stop,
            "nightModeEnabled": enable,
        }

        log_msg_action = "set night mode"
        return self.make_request(index, body, log_msg_action)

    def set_humidity(self, index, humidity_low=None, humidity_high=None):
        """Set humidity level"""
        if humidity_low is None:
            humidity_low = self.thermostats[index]["humSP"]
        if humidity_high is None:
            humidity_high = self.thermostats[index]["dehumSP"]
        body = {"dehumSP": humidity_high, "humSP": humidity_low}

        log_msg_action = "set humidity level"
        return self.make_request(index, body, log_msg_action)
