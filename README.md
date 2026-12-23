# tally

A small ledger of what a fleet of self-hosted apps spends on the Claude API.

Several apps share one monthly API credit, and each knows at most its own
usage. Once an hour, `tally` asks Anthropic's Usage and Cost Analytics API what
was spent, by API key, model, and hour, and stores the answer in SQLite. It
serves a summary of the current credit cycle: spent, remaining, and projected,
by app, by model, and by day.

Anthropic reports cost per API key, so one key per app, named after the app, is
all the attribution needs. No app changes its code, and tally never sees or
proxies API traffic.

It shows the cycle on one web page, and an MCP tool lets a Claude session ask
what has been spent. Alerts are planned; see the open `Prompt:` issues.

## Before you install

These steps are in the [Claude Console](https://platform.claude.com).

1. **Make sure you can create Admin keys.** Open
   <https://platform.claude.com/keys/admin-keys>. If it offers to convert to a
   team organization, do that first. The Console says that API keys, usage,
   credits, and billing stay as they are.

   Convert the Console organization that is already linked to your plan's API
   credit, which is the one whose Billing page shows "Promotional credits". Do
   not create a new organization: the credit link cannot be moved without
   contacting support. This is a Console organization, not the claude.ai Team
   plan. Moving to the Team plan would end a Max plan's credit link, and the
   Team plan cannot use the Admin API. See
   [API credits for subscribers](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers).

2. **Create one API key per app**, named after the app: `logwatch`,
   `cookbooks`, `cookbooks-ask`, `matinee`, `steam-backlog-triage`, `wonderful`,
   `woodshed`, `hey-claude-relay`, `mcp-evals`, and `muster`. Put each one in
   that app's own config in place of the shared key, and then disable the old
   shared key. Until that is done, everything shows under the old key's name.

3. **Create one Admin key** on the Admin keys page (this needs the admin role),
   with an expiration date. It goes in `/etc/conf.d/tally` as
   `ANTHROPIC_ADMIN_KEY` after the install. Read [The Admin key](#the-admin-key)
   first.

4. **Look up the credit.** The Promotional credits section of the Billing page
   shows its amount and expiry date. They become `CREDIT_USD` and `CYCLE_DAY`.

5. **Optional: cap one app.** For a hard limit on a single app, put its key in
   its own workspace, and set that workspace's spend limit in the Console. Tally
   does not need workspaces.

## Install

Tally runs on Alpine Linux with OpenRC and Python 3.12 or later. It uses only
packaged software: Flask, gunicorn, PyJWT, cryptography, and tzdata.

First check what is already listening:

```sh
ss -ltnp
```

If port 8795 is taken, choose another before installing. The installer keeps
this value and adds the other settings:

```sh
echo "PORT='8796'" > /etc/conf.d/tally
```

Then copy `dist/setup-tally.sh` to the host and run it as root:

```sh
sh setup-tally.sh
```

Put the Admin key, the credit, the cycle day, and your own network (`LAN_CIDRS`)
in the settings file, restart, and run the first sync by hand:

```sh
vim /etc/conf.d/tally
rc-service tally restart
/etc/periodic/hourly/tally-sync
tail /var/log/tally.log
```

To upgrade, run a newer `setup-tally.sh`. It replaces the app, adds settings
that are missing from the settings file, and never changes a value or the
ledger.

| Path | What it is |
|---|---|
| `/opt/tally` | The app, replaced on every install |
| `/etc/conf.d/tally` | Settings, readable by root and the `tally` group only |
| `/var/lib/tally` | The ledger (`tally.db`), private to the `tally` user |
| `/etc/init.d/tally` | The web app's OpenRC service |
| `/etc/periodic/hourly/tally-sync` | The hourly sync, run by `crond` |
| `/var/log/tally.log` | Output of both |

## Settings

They live in `/etc/conf.d/tally`, which is a shell file: keep each value in
single quotes, which also takes care of spaces and commas. An empty value means
the default. Run `rc-service tally restart` after a change.

| Setting | Default | Meaning |
|---|---|---|
| `PORT` | `8795` | Port the web app listens on. |
| `BIND` | `0.0.0.0` | Address the web app listens on. |
| `DATA_DIR` | `/var/lib/tally` | Where the ledger is kept. |
| `ANTHROPIC_ADMIN_KEY` | none | The Admin key. Without it, the web app runs but says it is not configured, and the sync fails. |
| `ANTHROPIC_BASE_URL` | `https://api.anthropic.com` | Where the Admin API is. Must be `https`, except on loopback. |
| `CREDIT_USD` | `100` | The monthly API credit, in USD. |
| `CYCLE_DAY` | `1` | Day of the month the credit renews, 1 to 31. In a shorter month, the last day. |
| `TZ` | `UTC` | Time zone in which days and cycles start, such as `America/New_York`. |
| `APP_ALIASES` | none | Merges keys into one app: comma-separated `key-name=app` pairs, such as `cookbooks-ask=cookbooks`. Matching is exact and case-sensitive. |
| `CF_TEAM_DOMAIN` | none | Cloudflare Access team domain, such as `example.cloudflareaccess.com`. |
| `CF_AUD` | none | Audience tag of the Cloudflare Access application. |
| `ALLOWED_EMAILS` | none | Comma-separated emails allowed through Access. Empty allows everyone that Access lets in. |
| `LAN_CIDRS` | loopback and the three RFC 1918 ranges | Comma-separated networks that need no login. Narrow it to your own network if you like. |
| `LAN_HOSTS` | none | Comma-separated local hostnames that LAN devices may use for tally. IP addresses and `localhost` always work. |
| `API_TOKEN` | none | Bearer token for scripts. Empty turns token access off. |
| `MCP_TOKEN` | none | Bearer tokens for the [MCP endpoint](#asking-from-claude), comma-separated so that one can be rotated. Empty turns the endpoint off. |

## The page

`GET /` is one page with no JavaScript and nothing loaded from elsewhere. It
works on a phone, follows the light or dark setting of the device, and reloads
itself every 15 minutes. From the top:

- **A banner**, only when the last sync failed (with the error) or no sync has
  succeeded in 3 hours.
- **This cycle**: spent of the credit, a bar, what remains, the cycle's dates,
  and the days left. A tick on the bar marks how far through the cycle the data
  is, so spend ahead of pace shows. The bar changes colour at 80 percent and
  again at 100 percent, with a line of text that says the same.
- **Projection**: where the cycle ends at this pace, over or under the credit.
- **By app** and **By model**: spend, share, requests, and a bar, biggest first.
  `unattributed` is always the last row of the app table. A key ID in monospace
  is a key with no name.
- **By day**: each day of the cycle so far, newest first, with bars scaled to
  the biggest day.
- **Freshness**: when the last sync ran, whether it succeeded, and how far
  Anthropic's data goes, in the `TZ` time zone.

Until `ANTHROPIC_ADMIN_KEY` is set, the page shows the setup steps instead.

## Asking from Claude

`POST /mcp` is a read-only MCP server (Streamable HTTP, stateless, JSON answers)
with one tool, `get_fleet_spend`. Its optional `period` is `cycle` (the default)
or `previous`. It answers with a short summary and the same figures as
structured data. The previous cycle has no projection, and its remaining amount
is measured against the present `CREDIT_USD`.

It is off, and answers 404, until `MCP_TOKEN` is set. Make a token, put it in
the settings file, and restart:

```sh
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
vim /etc/conf.d/tally
rc-service tally restart
```

Each request must send `Authorization: Bearer <token>`. To rotate, set both
tokens (`MCP_TOKEN='old,new'`), move the client to the new one, then remove the
old one.

A Claude connector cannot pass an interactive Access login, so the Access and
LAN rules do not apply to `/mcp`: the token is its only lock. In the Cloudflare
tunnel, publish only the `/mcp` path for this, with an Access application for
that path that has a bypass or service-token policy. Keep the page and
everything else behind the email login. The connector URL then looks like
`https://tally.example.com/mcp`. A client has to be able to send the bearer
token itself. For example, in Claude Code:

```sh
claude mcp add --transport http tally https://tally.example.com/mcp \
  --header "Authorization: Bearer <token>"
```

A request from a browser page is refused unless its `Origin` is `claude.ai`,
`claude.com`, `localhost`, an IP address, or a name in `LAN_HOSTS`.

## Home Assistant

To show the numbers as Home Assistant sensors, see [Home Assistant](docs/home-assistant.md).

## Reading the numbers

- **The data is late.** Anthropic's cost data typically appears within 4 hours
  and can take up to 24. `data_refreshed_at` says how recent it is. Amounts can
  also be revised later, so tally reads the whole current cycle again every
  hour, and the previous cycle once a day.
- **`remaining_usd` is arithmetic, not a balance.** It is `CREDIT_USD` minus
  what was spent in the cycle. There is no documented API for the credit
  balance, so tally cannot see a credit that was changed, used before the cycle,
  or run out. The Billing page is the authority. It can be negative.
- **`spent_usd`** is cost after discounts and before credits.
- **`projected_usd`** assumes the pace so far continues. It is null until the
  data covers the first 48 hours of a cycle.
- **`unattributed`** is usage without an API key, such as the Console playground.
  A key that tally does not know shows as its raw ID.
- **`stale`** is true when no sync has succeeded in the last 3 hours.

Claude Code usage covered by a subscription is not included, and the API credit
does not pay for it.

## Endpoints

| Path | Answer |
|---|---|
| `GET /` | [The page](#the-page) |
| `GET /api/summary` | The summary as JSON. Every amount is there twice: as a string in USD with two decimals, and as an integer in micro-USD |
| `POST /mcp` | [The MCP endpoint](#asking-from-claude), with its own login |
| `GET /healthz` | `{"status": "ok"}` when the database opens. No login, and no data |

Everything except `/healthz` and `/mcp` needs one of these:

- a valid Cloudflare Access token, which Access adds to each request it lets
  through. A request with a bad token is refused, wherever it comes from.
- `Authorization: Bearer <API_TOKEN>`, when `API_TOKEN` is set.
- a peer address in `LAN_CIDRS`, with an IP address, `localhost`, or a name in
  `LAN_HOSTS` as the host in the URL. Requests that came through Cloudflare do
  not count as local.

Never expose tally publicly except behind Cloudflare Access (the `/mcp` path
may bypass it, as [above](#asking-from-claude)), and do not put the public
hostname in `LAN_HOSTS`.

## The Admin key

**This key can manage the whole organization**: its members, its workspaces, and
its API keys. It cannot call models. Tally only ever sends two requests with it,
both of them reads:

- `GET /v1/organizations/api_keys`
- `GET /v1/organizations/analytics/cost`

The key is kept in `/etc/conf.d/tally`, which only root and the `tally` group can
read. Tally does not log it, return it, or put it in a command line.

To rotate it, create a new Admin key in the Console, replace the value in
`/etc/conf.d/tally`, restart the service, and run
`/etc/periodic/hourly/tally-sync`. When the log shows a successful sync, disable
the old key. Do the same before the key expires: an expired key shows up as a
failed sync.

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

[CLAUDE.md](CLAUDE.md) has the full set of checks and the rules for changes.

## License

MIT
