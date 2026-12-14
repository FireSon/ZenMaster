# Roadmap

Planned features, with the issue they come from.

## Planned

- **Calibration on a sunny day** ([#68](https://github.com/FireSon/ZenMaster/issues/68)). A battery starts a calibration by itself after 30 days without reaching 100 % SoC, and reaching 100 % resets that count. ZenMaster raises `soc_max` to 100 % and charges the battery full on a day with enough solar, before those 30 days have passed.
- **No export when it costs money.** When exporting costs money (a negative feed-in price), ZenMaster throttles the solar panels through the curtailment (derate) entity of each solar group, so the meter does not export. The `allow_export` switch and the derate entity per solar group already exist, but the regulation does not use them yet.
- **Cooling** ([#166](https://github.com/FireSon/ZenMaster/issues/166)). The house model only heats today. ZenMaster also plans cooling with an air conditioner or heat pump, such as pre-cooling on solar surplus in summer.
- **Keep the home battery out of the car** ([#167](https://github.com/FireSon/ZenMaster/issues/167)). A setting per EV: the home battery does not discharge into the car. The car's own draw comes off the demand only while the battery would discharge, so the battery still charges with the solar that is really left over.
