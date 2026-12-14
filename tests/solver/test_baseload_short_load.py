import asyncio
from datetime import datetime
from types import SimpleNamespace

import numpy as np

from custom_components.zenmaster.const import Phase
from custom_components.zenmaster.solver.baseload import BaseLoad
from custom_components.zenmaster.solver.consumers.short_load import ShortLoad


def test_a_short_load_stays_in_the_house_load() -> None:
    # P1 1.0 kW with a dryer of 0.3 kW and a Quooker of 0.1 kW: the dryer is planned on its own and comes off, the Quooker is planned by nobody and stays
    means = {"p1": 1.0, "dryer": 0.3, "quooker": 0.1}
    quooker = ShortLoad()
    quooker.id, quooker.power_entity = "quooker", "quooker"
    consumers = [SimpleNamespace(id="dryer", power_entity="dryer", phase=Phase.all), quooker]
    lp = SimpleNamespace(globals={"p1": {"total": [("p1", 1)]}, "phases": 1, "batteries": [], "consumers": consumers})
    load = BaseLoad()
    load.profile = np.zeros((3, 7, 24))

    async def buckets(lp, p1_ids, all_ids):
        return {sid: {(wd, h): [means[sid], 1] for wd in range(7) for h in range(24)} for sid in all_ids}

    load.history_buckets = buckets
    asyncio.run(load.load_history(lp, datetime(2026, 12, 5)))
    assert abs(float(load.profile[0, 0, 0]) - 0.7) < 1e-9


def test_two_consumers_on_one_meter_come_off_once() -> None:
    # P1 1.0 kW with a charger of 0.4 kW that two cars share: the charger comes off once, not once per car
    means = {"p1": 1.0, "charger": 0.4}
    consumers = [SimpleNamespace(id=car, power_entity="charger", phase=Phase.all) for car in ("kia", "vw")]
    lp = SimpleNamespace(globals={"p1": {"total": [("p1", 1)]}, "phases": 1, "batteries": [], "consumers": consumers})
    load = BaseLoad()
    load.profile = np.zeros((3, 7, 24))

    async def buckets(lp, p1_ids, all_ids):
        return {sid: {(wd, h): [means[sid], 1] for wd in range(7) for h in range(24)} for sid in all_ids}

    load.history_buckets = buckets
    asyncio.run(load.load_history(lp, datetime(2026, 12, 5)))
    assert abs(float(load.profile[0, 0, 0]) - 0.6) < 1e-9
