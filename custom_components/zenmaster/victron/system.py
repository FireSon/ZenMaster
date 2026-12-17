"""VictronSystem: a single-phase Multiplus with its battery behind its own GX, steered per fleet mode through the ESS settings while ESS keeps the grid at its setpoint."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from ..config import IDENTITY, ConfigField
from ..const import DOMAIN, DistributionMode, PhaseModi
from ..deye.logger import ModbusTcp, Refused
from ..device import DeviceState, DistributionDevice, ProfileCharge, ProfileDischarge
from ..modbus import decode, encode
from ..number import HaNumber
from ..select import HaSelect
from ..sensor import HaSensor

if TYPE_CHECKING:
    from .driver import Product, VictronDriver

_LOGGER = logging.getLogger(__name__)

PORT = 502
UNIT = 100  # com.victronenergy.system, settings and hub4 on every GX
POLL_S = 5.0
STOP_S = 10.0  # s the hand back on unload waits for the loop to stop
OFFLINE_POLLS = 3  # failed polls before the system counts as offline

# the registers of Victron's dbus_modbustcp attributes.csv, the unit ids of its unitid2di.csv
BATTERY = (840, 5)  # /Dc/Battery: voltage (0.1 V), current, power (W), soc (%), state
VOLTAGE, POWER, SOC = 840, 842, 843
SERIAL = (800, 6)  # system /Serial: the VRM id, twelve characters
NOMINAL = (130, 2)  # vebus /Ac/Out/NominalInverterPower, W, uint32
VEBUS_UNITS = (227, 228)  # the VE.Bus port of a Cerbo GX, of a Multiplus-II GX
CAPACITY, BATTERY_UNIT = 309, 225  # battery /Capacity in 0.1 Ah, on a CAN-bus BMS
MAX_DISCHARGE, MAX_CHARGE_A = 2704, 2705  # /Settings/CGwacs/MaxDischargePower in 10 W, /Settings/SystemSetup/MaxChargeCurrent in A; -1 is no limit
MIN_SOC = 2901  # /Settings/CGwacs/BatteryLife/MinimumSocLimit in 0.1 %
SETPOINT = 2716  # hub4 /Overrides/Setpoint: the grid setpoint in W, int32, no setting so no flash write; 0 is no override
CONTROL = ((MAX_DISCHARGE, 2), (MIN_SOC, 1), (SETPOINT, 2))  # the blocks that hold them
OPEN = -1


class VictronSystem(DistributionDevice):
    """A Multiplus behind its GX; ESS regulates the grid until we steer it through its limits: EXTERNAL when it may be steered, else CONTROLLER."""

    CONFIG = [
        *IDENTITY,
        ConfigField("sn", {"text": {}}, cast=str, readonly=True),
        ConfigField("ip", {"text": {}}, cast=str),
        ConfigField("port", {"number": {"min": 1, "max": 65535, "mode": "box"}}, cast=int, required=False),
        ConfigField("allow_control", {"boolean": {}}, cast=bool),
        ConfigField("kwh", {"number": {"step": 0.1, "unit_of_measurement": "kWh"}}, cast=float),
        ConfigField("pwr_max", {"number": {"min": 0, "step": 100, "unit_of_measurement": "W", "mode": "box"}}, cast=int),
        *(ConfigField(k, {"entity": {}}, readonly=True) for k in ("soc", "soc_min", "soc_max", "battery_voltage", "home_input", "home_output", "home_input_aggr", "home_output_aggr", "power_phase")),
    ]

    def __init__(self, hass: HomeAssistant, driver: VictronDriver, subentry_id: str | None, name: str, data: dict[str, Any], product: Product) -> None:
        self.driver = driver
        self.sn: str = data["sn"]  # the identity: the serial (VRM id) of the GX
        self.model: str = data.get("product") or "Multiplus"
        self.ip: str = data.get("ip") or self.sn
        self.port = int(data.get("port") or PORT)
        self.allow_control: bool = bool(data.get("allow_control"))  # off by default: the control is not confirmed on a device
        pwr_max = int(data.get("pwr_max") or 0)  # W both ways: read from the GX at the first poll, else entered in the panel

        # the registry entry first: the entities find their device there
        dr.async_get(hass).async_get_or_create(config_entry_id=driver.entry_id, config_subentry_id=subentry_id, identifiers={(DOMAIN, self.sn)}, name=name, manufacturer=driver.manufacturer, model=self.model)
        DistributionDevice.__init__(self, hass, self.sn, [ProfileDischarge(pwr_max), ProfileCharge(-pwr_max)], name, subentry_id)
        self.kwhsensor.update_value(float(data.get("kwh") or 0))
        self.info_read = False  # the power and the capacity are asked once a start

        # the control: whether we steer it, the request and the last one sent, and the GX's own floor from before we took it, put back on the hand back
        self.client = ModbusTcp(self.ip, self.port, UNIT)
        self.battery_voltage = 0.0  # V, the entity writes it: a charge current is W over this
        self.control = self.allow_control  # after a start it may still hold our last command, so one we may steer is handed back first
        self.held: dict[int, int] | None = None
        self.request: tuple[int, DistributionMode] | None = None
        self.sent: tuple[int, DistributionMode] | None = None
        self.refused: set[int] = set()
        self._silent = 0
        self.stopped = False  # set on unload: the loop ends even when a request swallows the cancel
        self.device_task = asyncio.get_running_loop().create_task(self.device_loop())

    def unload(self) -> None:
        # the loop stops; a system under our control is handed back on its way out, then the connection closes
        self.stopped = True
        self.device_task.cancel()
        self.hass.async_create_task(self.close())

    async def close(self) -> None:
        try:
            # the loop may still be inside a send: wait until it has stopped, so it cannot write over the hand back
            await asyncio.wait({self.device_task}, timeout=STOP_S)
            if self.control:
                await self.restore()
        finally:
            self.client.close()

    def subentry_data(self) -> dict[str, Any]:
        return {"product": self.model, "sn": self.sn, "ip": self.ip, "port": self.port, "kwh": self.kwh, "pwr_max": self.pwr_max, "allow_control": self.allow_control}

    @property
    def pwr_max(self) -> int:
        return self.power_profile[0].power

    @pwr_max.setter
    def pwr_max(self, watts: int) -> None:
        # read from the GX or entered in the panel: both directions, their floor and bands follow, and the fleet reorders
        for profile, sign in ((self.power_profile[0], 1), (self.power_profile[1], -1)):
            profile.power = sign * int(watts)
            profile.__post_init__()
        if self.on_invalidate is not None:
            self.on_invalidate()

    def moved(self, ip: str) -> None:
        # SSDP found the GX on a new address: a new connection there, and the subentry follows
        self.client.close()
        self.ip = ip
        self.client = ModbusTcp(ip, self.port, UNIT)
        self.config_changed()

    def power(self, watts: int, mode: DistributionMode) -> int:
        watts = self.clamp(watts)
        # the loop sends a request once; the same one every tick changes nothing
        if self.state != DeviceState.OFFLINE:
            self.request = (watts, mode)
            self.power_setpoint = watts if mode in (DistributionMode.INDIVIDUAL, DistributionMode.MANUAL) else 0
            self.setpoint.update_value(self.power_setpoint)
        return self.power_actual

    def power_off(self) -> None:
        # hand back: without a request the loop puts the GX's own limits back
        self.request = None
        self.power_setpoint = 0
        self.setpoint.update_value(0)
        if self.state != DeviceState.OFFLINE:
            self.set_state(DeviceState.EXTERNAL if self.allow_control else DeviceState.CONTROLLER)  # one we may steer stays in the plan

    def entity_create(self) -> None:
        HaSensor(self, "soc", uom="%", device_class="battery", state_class="measurement")
        HaNumber(self, "soc_min", uom="%", minimum=0, maximum=100, restore=True, on_changed=self.soc_changed)
        HaNumber(self, "soc_max", uom="%", minimum=0, maximum=100, restore=True, on_changed=self.soc_changed)
        HaSensor(self, "battery_voltage", uom="V", device_class="voltage", state_class="measurement", precision=1)
        # the panel reads every battery on the same keys: the battery power is this system's home side
        HaSensor(self, "battery_input", "home_input", uom="W", device_class="power", state_class="measurement", aggr=True)
        HaSensor(self, "battery_output", "home_output", uom="W", device_class="power", state_class="measurement", aggr=True)
        self.entities["home_input_aggr"], self.entities["home_output_aggr"] = self.entities["battery_input_aggr"], self.entities["battery_output_aggr"]
        # what ZenMaster asks the system, so the command side is visible next to what it does
        self.setpoint = HaSensor(self, "power_setpoint", uom="W", device_class="power", state_class="measurement")
        self.setpoint.update_value(0)  # no command sent yet
        HaSelect(self, "power_phase", PhaseModi, on_changed=self.update_phase, restore=True)
        self.kwhsensor = HaSensor(self, "kwh", uom="kWh", device_class="energy_storage", state_class="measurement", restore=True)

    async def device_loop(self) -> None:
        while not self.stopped:
            try:
                # hand back or a new request first, then the poll
                if self.request is None and self.control:
                    await self.restore()
                elif self.request not in (None, self.sent):
                    await self.send(*self.request)
                await self.poll()
            except Exception:
                # the task must never die
                _LOGGER.exception("device task %s", self.device_id)
            await asyncio.sleep(POLL_S)

    def wanted(self, watts: int, mode: DistributionMode) -> dict[int, int]:
        # per mode the ESS limits; ESS keeps the grid at its setpoint within them, as a Deye on its own CT
        setpoint = mode in (DistributionMode.INDIVIDUAL, DistributionMode.MANUAL)
        if setpoint and watts > 0:
            # discharge: a grid setpoint ESS cannot reach, the discharge capped at the setpoint; the charge stays open, as on a Deye
            return {SETPOINT: -self.power_profile[0].power, MAX_DISCHARGE: watts // 10, MAX_CHARGE_A: OPEN}
        if setpoint and watts < 0:
            # charge: the other way round, the charge current at the battery voltage, the discharge closed
            amps = max(1, round(-watts / self.battery_voltage)) if self.battery_voltage else 0
            return {SETPOINT: self.power_profile[0].power, MAX_DISCHARGE: 0, MAX_CHARGE_A: amps}
        if setpoint or mode == DistributionMode.OFF:
            return {SETPOINT: 0, MAX_DISCHARGE: 0, MAX_CHARGE_A: 0}

        # on its own: the GX's grid setpoint, our soc_min as its floor, one direction closed in the SMART_* modes
        return {
            SETPOINT: 0, MIN_SOC: int(self.soc_min * 10),
            MAX_DISCHARGE: 0 if mode in (DistributionMode.SMART_CHARGING, DistributionMode.STORE_SOLAR) else OPEN,
            MAX_CHARGE_A: 0 if mode in (DistributionMode.SMART_DISCHARGING, DistributionMode.SMART_PASSTHROUGH) else OPEN,
        }

    async def send(self, watts: int, mode: DistributionMode) -> None:
        try:
            # what it holds now; the first time we take it, its own floor is kept for the hand back
            self.control = True
            held = await self.read_control()
            if self.held is None:
                self.held = {MIN_SOC: held[MIN_SOC]}
            wanted = self.wanted(watts, mode)
            await self.write_changed(wanted, held)

            # a setting it does not hold yet is sent again next round
            held = await self.read_control()
            _LOGGER.info("Victron %s: %s %d W, asked %s, holds %s", self.name, mode.name, watts, wanted, {a: held[a] for a in wanted})
            if missing := [a for a in wanted if a not in self.refused and held[a] != wanted[a]]:
                _LOGGER.warning("Victron %s: not held yet %s, again next round", self.name, missing)
                return
        except OSError as err:
            _LOGGER.warning("Victron %s: settings not written (%s)", self.name, err)
            return

        # sent: a setpoint or rest is ours, SMART_* regulate themselves on our limits
        self.sent = (watts, mode)
        setpoint = mode in (DistributionMode.INDIVIDUAL, DistributionMode.MANUAL)
        self.set_state(DeviceState.ACTIVE if setpoint or mode == DistributionMode.OFF else DeviceState.EXTERNAL)

    async def restore(self) -> None:
        # hand back: the override off and no power limits, its own floor back; the limits are not remembered, after a restart they could be our own; only a read back that shows them ends the control
        back = {SETPOINT: 0, MAX_DISCHARGE: OPEN, MAX_CHARGE_A: OPEN} | (self.held or {})
        try:
            await self.write_changed(back, await self.read_control())
            held = await self.read_control()
        except OSError as err:
            _LOGGER.warning("Victron %s: hand back failed (%s)", self.name, err)
            return
        if any(held[a] != v for a, v in back.items() if a not in self.refused):
            _LOGGER.warning("Victron %s: hand back not taken yet, again next round", self.name)
            return
        self.control, self.sent, self.held = False, None, None

    async def read_control(self) -> dict[int, int]:
        # the blocks that hold every register we may change, each as its signed value
        values: dict[int, int] = {}
        for start, count in CONTROL:
            r = await self.client.read(start, count)
            values |= {start: decode(r, "int32")} if start == SETPOINT else {start + i: decode([w], "int16") for i, w in enumerate(r)}
        return values

    async def write_changed(self, wanted: dict[int, int], held: dict[int, int]) -> None:
        # only what differs; a register the GX refuses is logged and left, the rest still goes
        for address, value in wanted.items():
            if held[address] != value and address not in self.refused:
                try:
                    await self.client.write(address, encode(value, "int32" if address == SETPOINT else "int16"))
                except Refused as err:
                    self.refused.add(address)
                    _LOGGER.warning("Victron %s: register %d refused (%s)", self.name, address, err)

    async def poll(self) -> None:
        try:
            r = dict(zip(range(BATTERY[0], BATTERY[0] + BATTERY[1]), await self.client.read(*BATTERY)))
        except OSError as err:
            self._silent += 1
            _LOGGER.debug("Victron %s: poll failed (%s)", self.name, err)
            if self._silent >= OFFLINE_POLLS and self.state != DeviceState.OFFLINE:
                # offline: what it has is no longer known, back online the request goes out again
                self.power_actual, self.sent = 0, None
                self.set_state(DeviceState.OFFLINE)
            return
        self._silent = 0
        self.update_status(r)
        if not self.info_read:
            await self.read_info()

    async def read_info(self) -> None:
        # once a start: the nominal power from the first VE.Bus unit that answers, the capacity from the BMS at the battery voltage; what is not there keeps the panel's value
        self.info_read = True
        changed = False
        for unit in VEBUS_UNITS:
            try:
                watts = decode(await self.client.read(*NOMINAL, unit=unit), "uint32")
            except OSError:
                continue
            if watts and watts != self.pwr_max:
                self.pwr_max = watts
                changed = True
            break
        try:
            if (kwh := round((await self.client.read(CAPACITY, 1, unit=BATTERY_UNIT))[0] / 10 * self.battery_voltage / 1000, 2)) and kwh != self.kwh:
                self.kwhsensor.update_value(kwh)
                changed = True
                if self.on_invalidate is not None:
                    self.on_invalidate()
        except OSError as err:
            _LOGGER.debug("Victron %s: no capacity from the BMS (%s)", self.name, err)
        # what the GX told, so a wrong pwr_max or kwh can be traced to its source
        _LOGGER.debug("Victron %s: pwr_max %d W, kwh %s", self.name, self.pwr_max, self.kwh)
        if changed:
            self.config_changed()

    def update_status(self, r: dict[int, int]) -> None:
        # the battery; /Dc/Battery/Power is positive while it charges, power_actual positive for discharge
        self.entity_update("soc", r[SOC])
        self.entity_update("battery_voltage", r[VOLTAGE] / 10)
        battery = -decode([r[POWER]], "int16")
        self.entity_update("battery_output", max(0, battery))
        self.entity_update("battery_input", max(0, -battery))
        _LOGGER.debug("Victron %s: soc %d %%, %.1f V, battery %d W", self.name, r[SOC], r[VOLTAGE] / 10, battery)

        # ESS regulates itself while we do not steer it; one we may steer counts in the plan as external
        self.power_actual = battery
        if not self.control or self.sent is None:
            self.set_state(DeviceState.EXTERNAL if self.allow_control else DeviceState.CONTROLLER)
