<p align="center">
  <img src="docs/logo.png" alt="ZenMaster" width="200">
</p>

<h1 align="center">ZenMaster · <i>Energy mastered. Zen at home.</i></h1>

<p align="center">
  <a href="https://github.com/FireSon/ZenMaster"><img src="https://img.shields.io/badge/HACS-Custom-orange.svg?style=for-the-badge" alt="HACS"></a>
  <a href="https://github.com/FireSon/ZenMaster/releases"><img src="https://img.shields.io/github/v/release/FireSon/ZenMaster?style=for-the-badge" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/FireSon/ZenMaster.svg?style=for-the-badge" alt="License"></a>
  <a href="https://my.home-assistant.io/redirect/config_flow_start/?domain=zenmaster"><img src="https://img.shields.io/badge/dynamic/json?style=for-the-badge&logo=home-assistant&logoColor=ccc&label=usage&suffix=%20installs&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.zenmaster.total" alt="Installs"></a>
</p>

<p align="center">
  <img src="docs/planning.png" alt="The planning tab" width="900">
</p>

ZenMaster is a Home Assistant integration that plans and steers a home battery fleet, heat pumps and other large loads against the dynamic energy price, the solar forecast and the house's own load. Every quarter of an hour it solves a linear optimisation (LP, with the HiGHS solver) over the next 48 hours and sends each device its setpoint.

## How it differs

Roughly three kinds of solutions exist for a home with a dynamic contract:

- **Rules and automations** (charge below price X, discharge above price Y). Simple and predictable, but every rule looks only at itself. The battery, the heat pump and the charger do not know of each other and often pick the same cheap hour.
- **Controllers that hold the grid at zero.** Fine against feeding in, but they do not look ahead: they do not know that tonight will be expensive or that the sun comes tomorrow.
- **Optimisers that make a plan.** This is where ZenMaster belongs.

What ZenMaster does differently within that last group is listed below.

## Why ZenMaster

| | |
|---|---|
| 🧮 **A real optimum, not rules** | One linear program over 192 quarters plans the batteries, the space heating, the pool and the electric boiler together; appliances, the EV and the hot water heat pump are placed in the cheapest windows around it, within the same phase limits. [The planner](https://github.com/FireSon/ZenMaster/wiki/The-Planner) |
| 🔋 **Every battery on its own** | Capacity, power limits, own solar input, round-trip loss and wear per pack. A pack that worked more than the fleet average costs a little more, so the work is spread. [Battery model](https://github.com/FireSon/ZenMaster/wiki/Battery-Model) |
| 🏠 **A heat pump that knows your house** | A two-store thermal model of air and building mass, calibrated every week from a year of recorder history. Night setback only when it pays. [House model](https://github.com/FireSon/ZenMaster/wiki/House-Model) |
| ⚡ **Phase aware** | Every device is planned on its phase and every phase stays under its share of the connection. Phases are detected from the power jumps in the recorder. [Solar, base load and phases](https://github.com/FireSon/ZenMaster/wiki/Solar-Base-Load-and-Phases) |
| 🚗 **EV charging that knows the price and your fuse** | Charge in the cheapest quarters up to your own price cap, on the solar surplus only, or ready by your departure time. Every quarter is capped to the room left on the car's phase, after the house, the heat pump and the appliances, so the car never pushes a phase over its limit. [Appliances and EV](https://github.com/FireSon/ZenMaster/wiki/Appliances-and-EV) |
| 🧺 **Washing machine, dryer, dishwasher** | ZenMaster learns the cycle of the appliance and starts it in the cheapest window before your deadline, through a smart plug, the pause button, remote start or your own automation. [Appliances and EV](https://github.com/FireSon/ZenMaster/wiki/Appliances-and-EV) |
| 📈 **48 hours, also past the day-ahead prices** | A price model fitted on the price history fills in the hours the day-ahead market has not published yet. [Price model](https://github.com/FireSon/ZenMaster/wiki/Price-Model) |
| 🧠 **Models that calibrate themselves** | The house model, the solar forecast per meter, the base load per phase and the cycles of your appliances are learned from your own recorder history. No U-value or COP curve to fill in. [Recorder](https://github.com/FireSon/ZenMaster/wiki/Recorder) |
| 🔌 **Local and multi-brand** | Zendure, Deye, Marstek, Anker SOLIX, Sessy and Victron, steered over their local APIs, with discovery over MQTT, mDNS, SSDP and Bluetooth. [Devices](https://github.com/FireSon/ZenMaster/wiki/Zendure) |

## How it works

<p align="center">
  <img src="https://raw.githubusercontent.com/FireSon/ZenMaster/main/docs/how-it-works.png" alt="How ZenMaster works: prices, solar forecast, base load and recorder history feed one plan every quarter hour, which steers the batteries, the heat pump and boiler, and the appliances and EV" width="900">
</p>

Each quarter hour ZenMaster collects the prices, the solar forecast and the expected base load, solves one plan for all devices and sends the setpoints. Between two plans a real-time controller divides the fleet setpoint over the batteries and guards the phase limits. The models behind it calibrate themselves from the Home Assistant recorder. [Read more](https://github.com/FireSon/ZenMaster/wiki/The-Planner)

## What it controls

| Device | Brands and types | Status |
|---|---|---|
| 🔋 Batteries | Zendure SolarFlow 800, 1600, 2400, 4000, Hyper 2000, Hub 1200, 2000, AIO 2400, Ace 1500 | ✅ [Zendure](https://github.com/FireSon/ZenMaster/wiki/Zendure) |
| 🔋 Hybrid inverters | Deye three-phase hybrid (SG04LP3 / SG05LP3 family and HV models) | ✅ [Deye](https://github.com/FireSon/ZenMaster/wiki/Deye) |
| 🔋 Batteries | Marstek Venus, Anker SOLIX Solarbank, Sessy, Victron Multiplus | 🧪 [Experimental brands](https://github.com/FireSon/ZenMaster/wiki/Experimental-Brands) |
| 🌡️ Space heating | Heat pump, steered by power, capacity, temperature or temperature difference | ✅ [House model](https://github.com/FireSon/ZenMaster/wiki/House-Model) |
| 🚿 Hot water | Hot water heat pump, electric boiler, pool heat pump | ✅ [Hot water tank](https://github.com/FireSon/ZenMaster/wiki/Hot-Water-Tank) |
| 🧺 Appliances | Dishwasher, washing machine, dryer, custom appliances | ✅ [Consumers](https://github.com/FireSon/ZenMaster/wiki/Consumers) |
| 🚗 EV charger | Off, solar, plan (target SoC before departure) or fast | ✅ [Appliances and EV](https://github.com/FireSon/ZenMaster/wiki/Appliances-and-EV) |
| 📊 Meters | The P1 meter you pick in the panel, the Zendure P1 and CT smart meters, the Deye grid meter | ✅ |

Do you have a Marstek Venus, an Anker SOLIX Solarbank, a Sessy or a Victron Multiplus? These brands are experimental and testers are welcome: share your findings, bugs and ideas in the [issues](https://github.com/FireSon/ZenMaster/issues).

Prices come from Zonneplan, Tibber, Frank Energie, EnergyCharts or NextEnergy, or the wholesale price with the tariffs of a supplier in the Netherlands, Belgium, Germany, France or Austria.

## Quick start

[![Open your Home Assistant instance and open the ZenMaster repository inside HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=FireSon&repository=ZenMaster&category=integration)

1. Install **ZenMaster** through HACS and restart Home Assistant.
2. Add the integration **ZenMaster** under Settings, Devices and services.
3. Open the ZenMaster panel in the sidebar, set the P1 meter and the price provider, and add your devices with **Add**.

Manual installation and the first setup step by step: [Installation](https://github.com/FireSon/ZenMaster/wiki/Installation).

Full documentation: [wiki](https://github.com/FireSon/ZenMaster/wiki).

## Support

If you find this project helpful and want to support its development, consider buying me a coffee!

<a href="https://www.buymeacoffee.com/fireson"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-orange.png" alt="Buy Me a Coffee" width="218"></a>

## Languages

The panel and the settings are available in Dutch, English, German, French and Polish.

## License

ZenMaster is licensed under the GNU General Public License v3.0. See [LICENSE](LICENSE).
