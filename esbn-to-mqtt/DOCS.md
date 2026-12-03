# esbn-to-mqtt App Docs

## Configuration

Configure these settings in the app:

- `esbn_username`
- `esbn_password`
- `mprn`
- `mqtt_host` - default `core-mosquitto`
- `mqtt_port` - default `1883`
- `mqtt_username`
- `mqtt_password`
- `poll_interval_hours` - default `6`
- `mqtt_discovery_prefix` - default `homeassistant`
- `mqtt_topic_prefix` - default `esbn_to_mqtt`
- `captcha_solver` - default `disabled`; set to `2captcha` to solve ESBN reCAPTCHA challenges
- `two_captcha_api_key` - required only when `captcha_solver` is `2captcha`
- `two_captcha_timeout_seconds` - default `120`
- `max_captcha_solves_per_day` - default `4`; set `0` to block paid attempts or `1`–`3` for a lower cap
- `hourly_statistics_enabled` — default `false`. Import hourly grid usage into Home Assistant Recorder.
- `tariff_enabled` - default `false`; enables import cost sensors
- `tariff_day_rate_eur_per_kwh` - VAT-inclusive day unit rate in currency/kWh
- `tariff_night_rate_eur_per_kwh` - VAT-inclusive night unit rate in currency/kWh
- `tariff_peak_rate_eur_per_kwh` - VAT-inclusive peak unit rate in currency/kWh
- `tariff_currency` - default `EUR`
- `log_level` - default `info`; accepted values `trace`, `debug`, `info`, `notice`, `warning`, `error`, `fatal`

## Energy Dashboard Setup

The app publishes MQTT discovery sensors that can be added to Home Assistant Energy:

- `ESBN Import Total` as grid consumption
- `ESBN Export Total` if export data exists
- `ESBN Last Update` as a diagnostic sensor

The app also publishes dashboard and diagnostic sensors:

- `ESBN Latest Interval Import` and `ESBN Latest Interval Export`
- `ESBN Today Import` and `ESBN Today Export`
- `ESBN Current Month Import` and `ESBN Current Month Export`
- `ESBN Data Lag`
- `ESBN Latest Interval Start`
- `ESBN New Values Processed`
- `ESBN HDF Rows Parsed`
- `ESBN HDF Export Stuck`
- `ESBN HDF Export Stuck Polls`
- `ESBN CAPTCHA Used`
- `ESBN Auth Path`

If tariff costing is enabled, the app also publishes:

- `ESBN Import Cost Total`
- `ESBN Today Import Cost`
- `ESBN Current Month Import Cost`
- `ESBN Current Tariff`
- `ESBN Current Tariff Rate`

## Opt-in hourly grid import

Use this on Home Assistant OS with Recorder and Home Assistant Core 2026.11 or newer. The app
uses its Supervisor API access to write long-term statistics. Your current MQTT setup still
provides the live sensors and diagnostics.

1. Set `hourly_statistics_enabled` to `true` in the app's Configuration tab, save, and restart the app.
2. After a successful poll, open **Developer tools > Statistics**. Find **ESBN Hourly Grid Import**
   with the meter-specific suffix shown in the app log. The ID starts with `esbn:grid_import_`.
3. In the Energy dashboard configuration, replace **ESBN Import Total** as the grid consumption
   source with **ESBN Hourly Grid Import**. Selecting both counts the same consumption twice.
   Keep **ESBN Export Total** for grid return if you use it. The hourly source covers grid import.
   Export and tariff-cost sensors still update on the existing MQTT schedule. For hourly
   grid import, leave automatic price calculation off. Home Assistant cannot calculate a
   cost from a fixed price or price entity for an external statistic.

The app combines two 30-minute import readings into each complete hour. The first import
backfills the hours in the current ESBN download. Later polls write new hours and any rows whose
cumulative sums changed after a correction. Older Recorder history stays available when the
ESBN download window moves or the app is reinstalled. Run one writer per meter on each Home
Assistant instance.

If a correction would affect a previously imported hour missing from the current download,
the app skips the Recorder update, logs the reason, and retries at the next poll. MQTT publishing
continues. To switch back, disable the option and restore **ESBN Import Total** as the grid
consumption source. Disabling the option leaves the imported history in Recorder. Switching
sources changes which history the Energy dashboard displays.

## Tariff Costing

Tariff rates are user-entered unit rates in currency/kWh. They should include whatever VAT or discount treatment you want reflected in Home Assistant. Standing charges, levies, PSO, and other bill items are intentionally out of scope.

The built-in smart tariff periods are:

- Night: 23:00-08:00 Europe/Dublin local time
- Peak: 17:00-19:00 Europe/Dublin local time
- Day: 08:00-17:00 and 19:00-23:00 Europe/Dublin local time

The app calculates cost from each 30-minute import interval and stores processed cost interval IDs in the app data directory so future polls do not double-charge the same HDF rows.

## Data Freshness

### Upgrading to Irish-local HDF timestamps

Existing installs migrate their cached interval and tariff keys automatically on the
first successful HDF download. The app saves the original file as
`state.json.before-local-time`, then atomically replaces `state.json` with the new
format. A saved `hdf_timestamp_version` prevents repeat migrations on later polls
or restarts. No manual reset of the accumulator is needed.

Migration retains the accumulated totals and history outside the current HDF
window. Replayed readings can correct tariff costs and recover autumn intervals
that the old parser collapsed, where the export still includes both readings.
The older keys-only state format has no saved values to reconcile, so its totals
are retained and both autumn folds are marked processed. Missing historical
readings cannot be reconstructed from those keys alone. Migration does not rewrite
statistics already stored in Home Assistant.

Unversioned state is treated as having the released parser's UTC-labelled wall
times. If you already converted your state with a custom timezone patch, verify
that conversion before upgrading and set `hdf_timestamp_version` to `2` while the
app is stopped; such state must not be shifted again. To roll back to the old
parser, stop the app and restore the matching pre-migration state backup as well.

### Polling and freshness

The app now fetches live ESBN data during each poll. Freshness depends on the source portal exposing updated readings and on the configured polling interval, so new consumption values can still lag behind the meter by a few hours.

The app stores ESBN session cookies in its Home Assistant app data directory and reuses them on later polls. This avoids a full username/password login on every poll when ESBN keeps the session valid.

If the latest ESBN interval does not advance while older rows keep falling out of the HDF export, the app increments `ESBN HDF Export Stuck Polls` and sets `ESBN HDF Export Stuck` after repeated observations. This usually means the ESBN HDF export endpoint is stale even though polling, login, and MQTT publishing are working.

## CAPTCHA Solving

ESBN can require an "I'm not a robot" check during sign-in. By default, the app detects this and backs off until the next poll.

If `captcha_solver` is set to `2captcha`, the app only calls 2Captcha after ESBN returns that reCAPTCHA challenge page. Normal session-cookie reuse and normal username/password sign-in do not call the solver. 2Captcha usage can incur charges. The app allows no more than one paid attempt per configured poll interval and no more than `max_captcha_solves_per_day` in a rolling 24-hour window. Failed attempts count toward the limit, and restarting the app does not reset the budget.

## Troubleshooting

- ESBN auth failures usually mean the username or password is wrong, or the session was rejected by ESBN before the portal reached the download step.
- When ESBN verification cannot be completed, the app backs off until the next configured poll, even when a solver is configured. Other poll failures use exponential backoff capped at the poll interval. Retry later, or sign in manually in a browser to confirm the account is usable.
- Missing data: confirm the selected MPRN has data available and that the account can see the relevant meter history.
- MQTT credential failures: verify `mqtt_host`, `mqtt_port`, `mqtt_username`, and `mqtt_password`, and confirm the broker is reachable from the app environment.
- Stale data: check the polling interval and the app logs for failed fetch or publish attempts.

## Logging

Logs redact credentials and raw MPRNs. Do not paste sensitive values, saved session cookies, or raw app data files into issues or support threads.
