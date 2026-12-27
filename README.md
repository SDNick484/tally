# tally

A small ledger of what a fleet of self-hosted apps spends on the Claude API.

Several apps share one monthly API credit, and each knows at most its own
usage. Once an hour, `tally` asks Anthropic's Usage and Cost Analytics API what
was spent, by API key, model, and hour, and stores the answer in SQLite. It
serves a summary of the current credit cycle: spent, remaining, and projected,
by app, by model, and by day. A history page compares cycles, and a CSV export
takes the figures elsewhere. It also shows what each app's money buys: fresh
input, cache writes, cache reads, output, or web search.

Anthropic reports cost per API key, so one key per app, named after the app, is
all the attribution needs. No app changes its code, and tally never sees or
proxies API traffic.

It shows the cycle on one web page, an MCP tool lets a Claude session ask what
has been spent, and [alerts](#alerts) reach your phone through Home Assistant.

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

To upgrade, run a newer `setup-tally.sh`, or let
[ha-deploy](#deploying-with-ha-deploy) do it. The installer replaces the app, adds settings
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

### Deploying with ha-deploy

[ha-deploy](https://github.com/SDNick484/ha-deploy) can take over from the
installer. It then deploys every green merge to `main` by itself, copies the
ledger first, and puts the last release back when a new one does not start.

Install tally as above first. Then, as root on a host where ha-deploy runs, clone
the repository for it:

```sh
install -d -o deploy -g deploy /srv/apps
su -s /bin/sh deploy -c 'git clone https://github.com/SDNick484/tally.git /srv/apps/tally'
vim /etc/ha-deploy/projects.conf
```

Add this line, with your own port if you changed it:

```
tally name="tally" mode=release repo=SDNick484/tally src=/srv/apps/tally dest=/opt/tally service=tally user=tally health=http://127.0.0.1:8795/healthz checks="release"
```

Then check it, and adopt the running install:

```sh
rc-service ha-deploy reload
su -s /bin/sh deploy -c 'ha-deploy manifest-check /srv/apps/tally/deploy/app.toml --project tally'
su -s /bin/sh deploy -c 'ha-deploy adopt tally --sha "$(git -C /srv/apps/tally rev-parse HEAD)"'
wget -qO- http://127.0.0.1:8795/healthz
```

The last command names the commit. From then on:

- The app is in `/opt/tally/current`. In the commands on this page that start with
  `cd /opt/tally`, use that folder instead.
- The installer's copy of the app is no longer used. Remove it with
  `rm -r /opt/tally/tally /opt/tally/LICENSE`, and `/opt/tally/deploy` if it is there.
- Running the installer again only adds missing settings. It leaves the app, the
  init script, the hourly sync, and the running service alone.
- To pause deploys, run `su -s /bin/sh deploy -c 'ha-deploy hold tally'`, and
  `release` in place of `hold` to go on.

If `adopt` fails, it stops, undoes nothing, and says what to put back.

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
| `APP_BUDGETS` | none | [Soft budgets](#soft-budgets) per credit cycle: comma-separated `app=usd` pairs, such as `cookbooks=30,woodshed=15`. |
| `CF_TEAM_DOMAIN` | none | Cloudflare Access team domain, such as `example.cloudflareaccess.com`. |
| `CF_AUD` | none | Audience tag of the Cloudflare Access application. |
| `ALLOWED_EMAILS` | none | Comma-separated emails allowed through Access. Empty allows everyone that Access lets in. |
| `LAN_CIDRS` | loopback and the three RFC 1918 ranges | Comma-separated networks that need no login. Narrow it to your own network if you like. |
| `LAN_HOSTS` | none | Comma-separated local hostnames that LAN devices may use for tally. IP addresses and `localhost` always work. |
| `API_TOKEN` | none | Bearer token for scripts. Empty turns token access off. |
| `MCP_TOKEN` | none | Bearer tokens for the [MCP endpoint](#asking-from-claude), comma-separated so that one can be rotated. Empty turns the endpoint off. |
| `ALERT_THRESHOLDS` | `50,80,100` | Percentages of `CREDIT_USD` that raise an alert, comma-separated, each from 1 to 1000. |
| `ANOMALY_MULTIPLE` | `3` | An app is flagged above this many times its median day. From 1 to 1000. |
| `ANOMALY_MIN_USD` | `1.00` | A day on which an app spent less than this is never flagged. |
| `ALERT_NEW_USAGE` | `1` | `0` turns off the alerts for [new keys, new models, and spend on inactive keys](#alerts). Only `1` and `0` are accepted. |
| `HA_URL` | none | Home Assistant, such as `http://homeassistant.example:8123`. |
| `HA_TOKEN` | none | A Home Assistant [long-lived access token](#setting-up-home-assistant). |
| `HA_NOTIFY_SERVICE` | none | The notify service without `notify.`, such as `mobile_app_phone`. |

## The page

`GET /` is one page with no JavaScript and nothing loaded from elsewhere. It
works on a phone, follows the light or dark setting of the device, and reloads
itself every 15 minutes. From the top:

- **A banner**, only when the last sync failed (with the error) or no sync has
  succeeded in 3 hours.
- **Alerts this cycle**, only when there are any: the newest five.
- **This cycle**: spent of the credit, a bar, what remains, the cycle's dates,
  and the days left. A tick on the bar marks how far through the cycle the data
  is, so spend ahead of pace shows. The bar changes colour at 80 percent and
  again at 100 percent, with a line of text that says the same.
- **Projection**: where the cycle ends at this pace, over or under the credit.
- **By app** and **By model**: spend, share, requests, and a bar, biggest first.
  `unattributed` is always the last row of the app table. A key ID in monospace
  is a key with no name. An app with a [soft budget](#soft-budgets) also shows
  its spend against it.
- **What the money buys**: one stacked bar per app, split by kind, with a
  legend and the same shares as text. See
  [what each kind means](#what-the-money-buys).
- **By day**: each day of the cycle so far, newest first, with bars scaled to
  the biggest day.
- **Freshness**: when the last sync ran, whether it succeeded, and how far
  Anthropic's data goes, in the `TZ` time zone.

Until `ANTHROPIC_ADMIN_KEY` is set, the page shows the setup steps instead.

The page ends with a link to the history.

## History and export

`GET /history` compares credit cycles, newest first: dates, spend, credit, what
was left unused or spent over it, the change from the cycle before, and the three
apps that spent most. The current cycle is marked as partial and has no change
figure.

- The **current credit** column is today's `CREDIT_USD` for every cycle. Tally
  does not know what the credit was in the past.
- The ledger stores only hours with spend, so it cannot tell how far back it was
  read. The list starts at the cycle of the earliest stored spend. A cycle before
  that is not listed, even if the backfill read it and found nothing.
- The oldest cycle is marked as possibly partial when its stored spend starts
  after its first day, and as partial when it starts before 1 January 2026.
- A later cycle with no stored spend is listed with 0.00 and a note. It had no
  spend, or it was never read, for example because the sync was off for more than
  a cycle. A backfill settles which.
- A change is measured against the cycle before, even when that one is partial.

`GET /api/export.csv` is the current cycle as CSV, with the columns `date`
(local, in `TZ`), `app`, `model`, `usd` (six decimals), and `requests`. Add
`?cycle=YYYY-MM-DD` for the cycle that contains that date, from the year 2000 on.
Anything else is refused with status 400. An app or model name that starts with
`=`, `+`, `-`, `@`, a tab, or a carriage return gets a leading single quote, so
that a spreadsheet does not run it as a formula. Each cycle on the history page
links to its CSV.

### Backfill

The sync reads the current and previous cycle. To fill in the spend from before
tally was installed, run this once, as root on the tally host, with the number of
cycles before the current one (1 to 12):

```sh
(set -a; . /etc/conf.d/tally; set +a; cd /opt/tally &&
  su -s /bin/sh tally -c 'python3 -m tally backfill --cycles 3')
```

It reads them oldest first, with their breakdown by kind, and prints a line for
each. Nothing before 1 January 2026, or more than 365 days back, can be read, and
the line says what was cut. Running it again is safe. It stops at the first error
and keeps the cycles already stored. A failed breakdown is reported and does not
stop it. It records no sync and raises no alerts. It does not run while a sync is
running, and says so.

## Soft budgets

The credit is shared, so one app can use up what the others need while the total
still looks fine. `APP_BUDGETS` gives an app an amount per credit cycle:

```sh
APP_BUDGETS='cookbooks=30,woodshed=15'
```

Set it in `/etc/conf.d/tally`, and restart. The names are app names as the page
shows them, after `APP_ALIASES`, matched exactly and case-sensitively. So with
`APP_ALIASES='cookbooks-ask=cookbooks'`, budget `cookbooks`, not
`cookbooks-ask`. `unattributed` can have a budget too. An amount is in USD, from
0 to 1000000000. A budget of 0 means the app should spend nothing: any spend is
over it. A malformed, negative, or repeated entry stops tally from starting, and
the message names the entry. A name that contains a comma cannot be given a
budget.

- The page shows each budget under the app's name, as spent of budget with a
  percentage (rounded down, and left out for a budget of 0). At 80 percent the
  row's bar turns the warning colour, and at 100 percent the alert colour, with a
  line of text that says the same. The bar's length is still the app's share of
  all spend, not of its budget.
- An app with a budget is listed even before it has spent anything.
- [Alerts](#alerts) are raised at 80 and 100 percent, once each per cycle. Once
  raised, one stays raised for that cycle, even if you change the budget.
- In `/api/summary` and the MCP tool, each entry of `by_app` has `budget_usd`,
  `budget_micro_usd`, and `budget_used` (a fraction of 1, so 1.2 is 20 percent
  over). All three are null without a budget, and `budget_used` is also null for
  a budget of 0. The previous cycle is measured against today's budgets, as it
  is against today's `CREDIT_USD`. The MCP tool's text names the apps that are
  over theirs.
- The budgets may add up to more than the credit. The page says so, and nothing
  else happens.

**A soft budget does not stop anything.** Tally only reports and notifies: it
never disables a key or changes a limit, and its figures are hours late. For a
hard cap, put the app's key in its own workspace, and set that workspace's
monthly spend limit on the
[Spend limits](https://platform.claude.com/spending/spend-limits) page of the
Claude Console. Anthropic applies it whether tally is running or not. Its month
need not line up with your credit cycle. See
[workspaces](https://platform.claude.com/docs/en/manage-claude/workspaces#setting-workspace-limits).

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

## Alerts

After each hourly sync, successful or not, tally checks eight rules. Each alert
is raised once, and nothing but a notification ever happens: tally does not
disable a key, change a limit, or stop an app.

- **Threshold:** spend in this cycle reached a percentage in `ALERT_THRESHOLDS`
  of `CREDIT_USD` (if one sync crosses several, only the highest is sent).
- **Projection:** the projected spend at the end of the cycle is more than
  `CREDIT_USD`.
- **Unusual spend:** an app, `unattributed` included, spent on the last complete
  UTC day more than `ANOMALY_MULTIPLE` times its median day over the 14 days
  before (days without spend count as zero), and at least `ANOMALY_MIN_USD`,
  once it has 7 days of history.
- **Stale sync:** no sync has succeeded for 24 hours, followed by one
  "recovered" notice at the next success.
- **App budget:** an app reached 80 or 100 percent of its
  [soft budget](#soft-budgets) in this cycle (if one sync crosses both, only the
  100 percent one is sent).
- **New key:** an API key has cost for the first time. Several keys found by the
  same sync come as one notification.
- **New model:** an app (after `APP_ALIASES`), `unattributed` included, has cost
  on a model it has not used before. An app's first models are not news, and
  when only new keys use the model, their new key alert speaks for it.
- **Inactive key:** a key that is `inactive` or `archived` has cost in an hour
  at least 24 hours after tally first saw it in that status, once per key per
  cycle.

The last three look only at cost from the last 7 days, and `ALERT_NEW_USAGE=0`
turns them off. New key and new model also stay quiet for spend that starts less
than 7 days after the oldest cost in the ledger, so a new install or an upgrade
does not announce everything it already had, and neither does a backfill. What
they do not send, while turned off too, is still remembered and is not sent
later. A key or an app renamed within 7 days of its first cost can be announced
under the new app name. Tally knows when it first saw a status, not when the
status was set, so after an upgrade that time starts at the first sync.

If you replace a shared key with one key per app, expect a new key alert for
them: one for those that the first sync with their spend finds, and one more for
each later sync that finds others. Set `ALERT_NEW_USAGE='0'` for the move to avoid
it, and set it back once each new key has spent.

A threshold that has been sent stays sent for that cycle, even if you raise
`CREDIT_USD` afterwards. A day is judged once Anthropic's data reaches 6 hours
past its end. The rules run as part of the sync, so if the sync never runs (the
host or `crond` is off), nothing alerts; the stale sensor under
[Home Assistant sensors](#home-assistant-sensors) covers that from outside.

Alerts are also listed on the page, in `alerts` in `/api/summary`, and in the
MCP tool's answer. A notification that cannot be delivered waits, and each
later sync tries again, oldest first. The same happens while any `HA_` setting
is empty, so what has collected is sent once all three are set. Delivery is at
least once: a notification can arrive twice if the sync is killed while sending.

### What to do when one arrives

| Alert | What to do |
|---|---|
| Threshold at 50 or 80 percent | Look at the page's **By app** table. If an app is spending more than you expect, check its model setting and how often it runs. |
| Threshold at 100 percent | Requests may now be failing for every app. Check the Billing page, and stop or reconfigure the apps that can wait. |
| App budget at 80 or 100 percent | The app is using more of the shared credit than you meant it to. Check its model setting and how often it runs, or raise its budget. Nothing stops it. |
| Projection | There is still time: lower the usage of the biggest apps, or accept that the credit ends before the cycle does. |
| Unusual spend | Check that app for a loop, a retry storm, or a wrong model setting. If its key may have leaked, disable it in the Console. |
| New key | Check that you created it and know which app uses it. If it is misnamed, rename it in the Console or set `APP_ALIASES`. If you do not know it, disable it in the Console. |
| New model | Check the app's model setting. If the change was not intended, set it back: a different model can multiply the cost of each request. |
| Inactive key | Something is still using the key, or the key was turned on for a while between two syncs. Check its status and usage in the Console, and archive it if it should not work. |
| Stale sync | Read `/var/log/tally.log`. The usual cause is an expired Admin key: [rotate it](#the-admin-key). |
| Recovered | Nothing. The figures are current again. |

### Setting up Home Assistant

1. In Home Assistant, open your profile (your name at the bottom of the
   sidebar), then **Security**, then **Long-lived access tokens**, and create
   one. It is shown only once. The token can do whatever its user can, so
   consider a separate user without admin rights for it.
2. Under **Developer tools**, **Actions**, search for `notify` and pick the one
   for your phone, such as `notify.mobile_app_phone`.
3. Put all three settings in `/etc/conf.d/tally`. Over `http`, the token crosses
   your network unencrypted, so keep that to a network you trust.

   ```sh
   vim /etc/conf.d/tally
   ```

4. Send a test, as root on the tally host:

   ```sh
   (set -a; . /etc/conf.d/tally; set +a; cd /opt/tally &&
     su -s /bin/sh tally -c 'python3 -m tally notify-test')
   ```

   It prints the HTTP status. 200 means Home Assistant accepted it, and 401
   means the token is wrong.

To see what would fire now without recording or sending anything, run the same
command with `python3 -m tally alerts --dry-run` in place of
`python3 -m tally notify-test`.

## Home Assistant sensors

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

### What the money buys

These are shares of **money**, not of tokens. The kinds have different rates, so
a small share of money can be a large share of tokens: cache reads in particular
cost far less per token than fresh input, and output costs more.

| Kind (on the page) | `kind` in the JSON | A large share suggests |
|---|---|---|
| fresh input | `uncached_input_tokens` | Prompt caching is missing, or the repeated part of the prompt does not come first. |
| cache writes | `cache_creation.ephemeral_5m_input_tokens`, `cache_creation.ephemeral_1h_input_tokens` | With few cache reads, caching does not pay for itself: the cache expires, or the prompt changes, before it is used again. |
| cache reads | `cache_read_input_tokens` | Caching is working. To spend less, shorten what is cached or call less often. |
| output | `output_tokens` | Look at the length of the answers, thinking included, or at the model. |
| web search | `web_search` | The app searches often. Limit the searches per request. |
| other | `code_execution`, `session_usage`, or a type tally does not know | Code execution, or Managed Agents session time. |

The breakdown comes in UTC days and covers only complete ones, so today is not
in it, and in other time zones a cycle's edges are off by up to a day. That is
why tally shows shares from it and never amounts. In `/api/summary` and the MCP
tool, each entry of `by_app` has `kinds`, a list of `kind` and `share` (a
fraction of 1). It is empty until the app has a breakdown.

The breakdown is fetched after the rest of each sync. If that fails, the failure
is in `/var/log/tally.log`, the sync still succeeds, and the shares stay as they
were. The previous cycle's breakdown is read with the first successful sync of a
UTC day, and if it fails then, it is read again the next day.

## Endpoints

| Path | Answer |
|---|---|
| `GET /` | [The page](#the-page) |
| `GET /history` | [Cycles compared](#history-and-export) |
| `GET /api/export.csv` | [A cycle as CSV](#history-and-export) |
| `GET /api/summary` | The summary as JSON. Every amount is there twice: as a string in USD with two decimals, and as an integer in micro-USD |
| `POST /mcp` | [The MCP endpoint](#asking-from-claude), with its own login |
| `GET /healthz` | `status` is `ok` when the database opens. `commit` and `repo` say what [ha-deploy](#deploying-with-ha-deploy) installed, and are null after a plain install. No login, and no data |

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
its API keys. It cannot call models. Tally only ever sends requests to two
endpoints with it, all of them reads:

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
