# Home Assistant

Tally's summary can feed Home Assistant as sensors, using Home Assistant's built-in
[REST integration](https://www.home-assistant.io/integrations/rest/). The
[`sensor.rest`](https://www.home-assistant.io/integrations/sensor.rest/) and
[`binary_sensor.rest`](https://www.home-assistant.io/integrations/binary_sensor.rest/)
pages list the options the example uses. The example is
[`home-assistant.yaml`](home-assistant.yaml), and the tests keep it in step with
`/api/summary`.

## What you get

| Entity | Shows | Source field |
|---|---|---|
| `sensor.tally_spent` | Spent this cycle, in USD | `spent_usd` |
| `sensor.tally_remaining` | Credit minus spent, in USD | `remaining_usd` |
| `sensor.tally_percent_used` | Spent as a percent of the credit | `spent_micro_usd`, `credit_micro_usd` |
| `sensor.tally_projected` | Projected spend at the end of the cycle | `projected_usd` |
| `sensor.tally_top_app` | The app with the most spend | `by_app[0]` |
| `binary_sensor.tally_stale` | On when no sync has succeeded in 3 hours | `stale` |
| `binary_sensor.tally_last_sync_failed` | On when the last sync failed | `last_sync_ok` |

The example asks tally once every 15 minutes (`scan_interval: 900`, in seconds).
All the sensors share that one request.

Where tally has no value yet, the entity is `unavailable`. It never shows a
misleading zero. A numeric sensor never shows the text `unknown`, because a sensor
with a unit has to render a number:

- `spent` and `remaining` are `unavailable` until `ANTHROPIC_ADMIN_KEY` is set
  (tally is not configured).
- `projected` is `unavailable` until the data covers the first 48 hours of a cycle.
- `top app` is `unavailable` while nothing has been spent. The list always starts
  with an entry, and at zero spend its name means nothing.
- `percent used` is `unavailable` when the credit is zero.
- `last sync failed` is `unavailable` before the first sync. Once a sync has run it
  is only ever `on` or `off`.

## Set it up

1. On the tally host, set a token. Choose a long random string, and put it in
   `/etc/conf.d/tally` with `vim`:

   ```sh
   API_TOKEN='<a long random string>'
   ```

   Then run `rc-service tally restart`. The installer does not set this value,
   and a later install leaves it alone.

2. In Home Assistant's `secrets.yaml`, put the whole header value. The word
   `Bearer` and the space belong in the secret:

   ```yaml
   tally_authorization: "Bearer <the same string as API_TOKEN>"
   ```

3. Replace `tally.example.com` in `home-assistant.yaml` with the tally host's name
   or address on your LAN, and add the file's `rest:` block to
   `configuration.yaml`, or to a package file. Then check the configuration and
   restart Home Assistant.

4. Under Developer tools, look at the `sensor.tally_*` and `binary_sensor.tally_*`
   states. Home Assistant fetches the resource when it starts.

## A gauge on a dashboard

```yaml
type: gauge
entity: sensor.tally_percent_used
name: Claude API credit used
unit: "%"
min: 0
max: 100
```

## Access

This path sends the bearer token over the LAN, straight to tally's port. It does
not go through Cloudflare Access. Use the tally host's LAN name or address in
`resource`, and not the public hostname. A request through the public hostname
is stopped by Access before it reaches tally.

Keep `API_TOKEN` out of anything you share. Home Assistant stores the header in
its own configuration, so anyone who can read `secrets.yaml` can read the token.
