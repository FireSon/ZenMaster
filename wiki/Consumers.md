# Consumers

Besides batteries, ZenMaster plans the large loads of the house. The space heating, the pool heat pump and the electric boiler are part of the linear program itself; so is the EV in the mode Price; appliances, the EV in its other modes and the hot water heat pump are placed in their cheapest windows and enter the plan as load on their phase. See [The planner](https://github.com/FireSon/ZenMaster/wiki/The-Planner).

A consumer can hang on the off-grid socket of a SolarFlow. The battery then feeds it on top of the delivery cap, see [Zendure](https://github.com/FireSon/ZenMaster/wiki/Zendure#off-grid-socket).

| Consumer | What ZenMaster does | Details |
|---|---|---|
| **Heat pump for space heating** | Reaches the evening setpoint at the lowest cost, with long, low runs | [House model](https://github.com/FireSon/ZenMaster/wiki/House-Model) |
| **Hot water heat pump and electric boiler** | Heats the tank in the cheapest window that still keeps it above its minimum | [Hot water tank](https://github.com/FireSon/ZenMaster/wiki/Hot-Water-Tank) |
| **Pool heat pump** | Keeps the pool in its temperature band at the lowest cost | [Hot water tank](https://github.com/FireSon/ZenMaster/wiki/Hot-Water-Tank) |
| **Dishwasher, washing machine, dryer, custom appliances** | Once armed, places the cycle in the cheapest window before its deadline, within the phase limits | [Appliances and EV](https://github.com/FireSon/ZenMaster/wiki/Appliances-and-EV) |
| **EV charger** | Off, solar (opportunistic while it pays), plan (reach a target SoC before departure) or fast | [Appliances and EV](https://github.com/FireSon/ZenMaster/wiki/Appliances-and-EV) |
| **Short load** | Leaves a short, large load such as a Quooker out of the battery regulation; never planned | [Short load](https://github.com/FireSon/ZenMaster/wiki/Consumers#short-load) |

## Heat pump for space heating

- The plan keeps only runs the heat pump can make: no blocks under its minimum power (higher in the cold) and no runs shorter than half an hour.
- The setpoint goes to the heat pump as power, capacity, temperature or temperature difference, whichever its control entity takes.

## Appliance switch types

An appliance is armed when it starts drawing power after a rest. The switch type sets how ZenMaster holds that cycle and lets it run.

| Switch type | At arming | In the cheapest window | Note |
|---|---|---|---|
| **Plug** | The smart plug is switched off | The plug is switched on | The appliance has to resume after a power cut |
| **Pause/resume** | The appliance's own pause button is pressed | Its resume button is pressed | For example Miele, or Home Connect washers and dryers |
| **Remote start** | Armed when its remote start allowed sensor turns on | Its start button is pressed | A cycle that already runs cannot be held, so a start without a plan is only shown as running. A program you stop or skip is not armed again until remote start goes off, see [Appliances and EV](https://github.com/FireSon/ZenMaster/wiki/Appliances-and-EV) |
| **Automation** | Nothing is switched | Nothing is switched | ZenMaster only publishes the status on `sensor.<appliance>_state` |

### Automation switch type

Your own automation holds the cycle on `armed` and lets it run on the change from `armed` to `planned` or `running` (the latter covers a direct start):

```yaml
triggers:
  - trigger: state
    entity_id: sensor.vaatwasser_state
    from: armed
    to: [planned, running]
actions:
  - action: button.press
    target:
      entity_id: button.vaatwasser_resume   # the appliance's own resume or start
```

### Arming by hand

With another switch type, an appliance that waits without drawing power is armed by pressing `button.<appliance>_arm`, for example from an automation. With a plug, that button also switches the plug off, and with pause/resume it presses the pause button, so an appliance that already runs waits for its window.

### Every day

With a plug, **Hours per day** runs the load once a day for that long in the cheapest window, without arming it, and switches the plug off again. See [Appliances and EV](https://github.com/FireSon/ZenMaster/wiki/Appliances-and-EV#a-daily-run).

### Program duration

With a program duration sensor (for example Home Connect's estimated total program time) the learned cycle is stretched or shortened to the selected program's length.

## Short load

A short load is a large load that runs for seconds, such as a Quooker on a smart plug. By the time the batteries have followed it, it is gone again. Add it with the **Short load** tile: a name, its power measurement and, under Expert, its phase.

- Its power comes off the demand the batteries follow, see [Real-time control](https://github.com/FireSon/ZenMaster/wiki/Real-Time-Control). The P1 meter, its phases and the phase guard keep the real reading.
- It is never planned and has no switch. It stays in the base load of the house, so the plan still counts on its energy, see [Solar, base load and phases](https://github.com/FireSon/ZenMaster/wiki/Solar-Base-Load-and-Phases).
