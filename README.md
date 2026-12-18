# Beestat Statistics

Use your Beestat history in Home Assistant: chart HVAC statistics, see
cloud-reported schedules and alerts beside your existing devices, and estimate
filter use from recorded blower runtime (Beestat fan time, or furnace-power blower time when configured and higher).

Keep your existing HomeKit/Ecobee integration for live thermostat control.

## Get connected

You need Home Assistant **2026.12.2 or later**, Recorder, and a Beestat API key
for an account that exposes at least one identifiable thermostat. Matching local
HomeKit/Ecobee devices are useful but are not required for history imports.

1. In **Settings > Marketplace**, select **Add from link**, enter
   `https://github.com/ItsColby/beestat-statistics` and select **Add**. Adding a
   custom repository asks you to connect GitHub through device sign-in.
2. Install the integration and restart Home Assistant.
3. Under **Settings > Devices & services**, add **Beestat Statistics** and enter
   the API key. Keep the default API URL unless you need another supported
   HTTPS endpoint.
4. [Choose sources and review mappings](docs/usage.md#choose-what-to-include).

## Check the result

After the initial import, check source freshness on each thermostat device and
**Status** and **Import partial** on the Beestat service device. Check Repairs
for mapping issues. See [troubleshooting](docs/usage.md#resolve-a-problem).

## Put the information to use

- [Daily and hourly statistics](docs/usage.md#historical-statistics)
- [Schedules, alerts and health entities](docs/usage.md#context-and-health-entities)
- [Filter records and estimates](docs/usage.md#maintain-a-filter-record)
- [Action schemas](custom_components/beestat_statistics/services.yaml) for automations.

## Find the next step

- [User guide](docs/usage.md)
- [Architecture](docs/architecture.md)
- [Development](docs/development.md)
- [Releases](https://github.com/ItsColby/beestat-statistics/releases)
- [Issue tracker](https://github.com/ItsColby/beestat-statistics/issues)
