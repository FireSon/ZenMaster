from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

from ..solver.battery import DistributionEntry
from .bare import plain


class Stand(SimpleNamespace):
    # a stand-in for the distribution or a battery: plain values only, hashable on identity because the plan ranks batteries as dict keys
    __hash__ = object.__hash__

    def entity_update(self, key: str, value: Any) -> None:
        pass

    def add_entity(self, entity: Any) -> None:
        pass


def fleet(live: DistributionEntry, values: dict[str, dict[str, Any]]) -> DistributionEntry:
    real = live.distribution
    # per real battery a stand with what the plan reads of it, as values; its own panels only by their entity id
    batteries, names = [], ("device_id", "name", "power_phase", "kwh", "soc", "soc_min", "soc_max", "state", "power_actual", "wear", "tail", "allow_control", "off_grid_consumer")
    for device in real.devices:
        battery = Stand(**{name: getattr(device, name) for name in names}, individual=None, calibrate=lambda days=device.calibrate(): days)
        battery.power_profile = [Stand(power=device.power_profile[False].power), Stand(power=device.power_profile[True].power)]
        battery.entities = {"solar": Stand(entity_id=getattr(device.entities.get("solar"), "entity_id", None))}
        vars(battery).update(values.get(device.device_id, {}))
        batteries.append(battery)

    # a stand for the distribution with what the plan reads of it; of its entities only the surplus, by its entity id
    entities = {"surplus": Stand(entity_id=getattr(real.entities.get("surplus"), "entity_id", None))}
    distribution = Stand(device_id=real.device_id, name=real.name, max_kw=real.max_kw, phases=real.phases, max_output=real.max_output, strategy=real.strategy, grid_weight=real.grid_weight, allow_export=real.allow_export, devices=batteries, optimize=False, plan_rank={}, _restore=[], entities=entities)
    vars(distribution).update(values.get("distribution", {}))

    # the entry on the stand, with every plain value of the live entry as a deep copy and the values the caller wants different last
    entry = DistributionEntry(distribution)
    for name, value in vars(live).items():
        if plain(value):
            setattr(entry, name, copy.deepcopy(value))
    vars(entry).update(values.get(live.id, {}))
    return entry
