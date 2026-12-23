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

A web page, an MCP tool, and alerts are planned; see the open `Prompt:` issues.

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
| `LAN_CIDRS` | loopback, `10.0.0.0/8`, and `172.16.0.0/12` | Comma-separated networks that need no login. The third RFC 1918 range, the /16 that most home routers use, is not in the default: add your own network if it is in that range. |
| `LAN_HOSTS` | none | Comma-separated local hostnames that LAN devices may use for tally. IP addresses and `localhost` always work. |
| `API_TOKEN` | none | Bearer token for scripts. Empty turns token access off. |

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
| `GET /` | The summary as plain text |
| `GET /api/summary` | The summary as JSON. Every amount is there twice: as a string in USD with two decimals, and as an integer in micro-USD |
| `GET /healthz` | `{"status": "ok"}` when the database opens. No login, and no data |

Everything except `/healthz` needs one of these:

- a valid Cloudflare Access token, which Access adds to each request it lets
  through. A request with a bad token is refused, wherever it comes from.
- `Authorization: Bearer <API_TOKEN>`, when `API_TOKEN` is set.
- a peer address in `LAN_CIDRS`, with an IP address, `localhost`, or a name in
  `LAN_HOSTS` as the host in the URL. Requests that came through Cloudflare do
  not count as local.

Never expose tally publicly except behind Cloudflare Access, and do not put the
public hostname in `LAN_HOSTS`.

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
