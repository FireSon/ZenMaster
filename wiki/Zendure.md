# Zendure

## Supported devices

| Type | Models |
|---|---|
| Batteries | SolarFlow 800, 1600, 2400 and 4000, Hyper 2000, Hub 1200 and 2000, AIO 2400, Ace 1500 |
| Smart meters | Zendure P1 and CT meters |

## How ZenMaster talks to a Zendure device

```mermaid
flowchart LR
    Z[ZenMaster] -->|1. local zenSDK HTTP API| D[Zendure device]
    Z -->|2. MQTT, own broker on port 8883| D
    Z -->|3. Bluetooth fallback| D
```

- Steered over the local zenSDK HTTP API where the device has it, otherwise over a local MQTT broker, with Bluetooth as fallback.
- Devices are found automatically over MQTT, mDNS and Bluetooth.
- **Pair via BLE** on a selected battery in the Add dialog puts it on the Wi-Fi and the broker over Bluetooth: of this browser (https, Chrome or Edge, next to the battery) or of Home Assistant, a Bluetooth proxy included. The browser remembers the network and its password.
- A device on zenSDK counts as offline only after five failed rounds in a row, with 30 seconds between them. A device that streams its reports counts as offline after three minutes of silence. While it is offline ZenMaster keeps trying to reach it, at most three minutes apart.
- An offline device, or a device whose loop did not run, is logged as an event: the first hour every quarter, after that every hour. A new address of a device is an event too.
- A device that announces a second address over mDNS (LAN and Wi-Fi) keeps its working zenSDK address.

## The own MQTT broker

ZenMaster runs its own MQTT broker for the Zendure devices, on port 8883 with TLS.

- A device the fleet knows may only speak for its own device id from its own address.
- A device that connects from an address ZenMaster does not know yet is admitted as a newcomer: it only reports until you let the fleet steer it.
- While a battery is being paired over Bluetooth, it may connect from a new address for ten minutes.

The Zendure settings for the connection: **Broker** is Internal (Home Assistant is the broker) or External (another broker, such as the EMQX add-on, with its address, port, user and password). **Status** shows whether the connection works, or why not: connecting, listening, port taken, connected, login refused, disconnected or unreachable. **MQTT log** writes every raw MQTT message, secrets masked, to `zenmaster_mqtt.jsonl` in the config folder (20 MB per file, 3 old files kept).

> [!WARNING]
> If another broker already holds port 8883 (for example the EMQX add-on), ZenMaster cannot start its broker and shows a notification. It then switches the Zendure setting Broker to External, with that broker on Home Assistant's own address, and Status shows whether it connects. To use the own broker again, stop that broker and set Broker back to Internal. If you keep EMQX 6, see [EMQX 6 setup for Zendure devices](https://github.com/FireSon/ZenMaster/blob/main/docs/emqx6-zendure-setup.md).

## Planning

- Every battery is planned on its own: its capacity, its power limits, its own solar input, its round-trip loss and its wear. See [Battery model](https://github.com/FireSon/ZenMaster/wiki/Battery-Model).
- The plan charges when power is cheap or solar is left over and discharges when it is expensive, within the phase limits of the connection.
- The phase of each battery is detected from its power jumps in the recorder history. See [Solar, base load and phases](https://github.com/FireSon/ZenMaster/wiki/Solar-Base-Load-and-Phases).
- A battery that has not been full for a while gets a growing discount in the plan to charge to 100 %, so the plan picks a cheap or sunny moment for it. On day 30 without a full charge, once above 80 % SoC, it leaves the fleet and charges to full. See [Battery model](https://github.com/FireSon/ZenMaster/wiki/Battery-Model).
- The plan charges a battery at its `charge_max_power`, so a SolarFlow set below its rated power gets enough charge quarters.
- A Hyper 2000 is steered through its HEMS command, which makes it follow faster. In this mode it charges with at most 800 W.
- The last percents of a charge take longer than the SoC shows; the plan learns that per battery and starts a charge to full earlier. See [Battery model](https://github.com/FireSon/ZenMaster/wiki/Battery-Model#tail-of-a-charge-to-full).
- A Hyper that reports an `autoModel` other than 0 ignores the limits ZenMaster writes; a Hyper that ZenMaster steers gets `autoModel` 0 written back once.

## Off-grid socket

A SolarFlow with an off-grid socket can feed a consumer on that socket, for example an EV, from its battery. The socket is not fed into the house, so what it draws does not count against the battery delivery cap (`max_output`, 800 W in Germany).

- Turn the socket on yourself on the device (off-grid mode normal or eco). ZenMaster never switches it.
- Pick the consumer on the socket with the setting `off_grid_device` on the SolarFlow. Only ZenMaster consumers can be picked.
- The planner then lets that battery deliver up to its own maximum while the consumer runs: the cap plus what the consumer draws. The other batteries keep to the cap, and the battery charges no more than its AC input minus the consumer. See [Battery model](https://github.com/FireSon/ZenMaster/wiki/Battery-Model).
- The consumer stays an ordinary consumer. It is not taken off the base load, because its power is in neither P1 nor the battery's grid side. See [Solar, base load and phases](https://github.com/FireSon/ZenMaster/wiki/Solar-Base-Load-and-Phases).

Where the socket's power comes from is set by the device's smartMode (measured on a SolarFlow 2400 AC):

| smartMode | Socket | Grid side of the device |
|---|---|---|
| 1 | fed from the battery on top of the setpoint, even at 0 W; P1 does not see it | the setpoint |
| 0 | fed from the grid through the device; P1 sees it, and it goes before charging | the battery follows the setpoint |

ZenMaster writes smartMode per fleet mode: 1 while delivering, 0 while charging, and only when the wanted value changes. A plan that delivers above the cap with a consumer on the socket therefore runs the socket from the battery. See [Real-time control](https://github.com/FireSon/ZenMaster/wiki/Real-Time-Control).
