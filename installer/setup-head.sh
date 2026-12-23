#!/bin/sh
# Installs or upgrades tally on Alpine Linux with OpenRC. Run it as root; running it
# again is safe. It never changes a setting's value and never touches the ledger.
#
# dist/setup-tally.sh is generated from this file by installer/build.sh, which appends
# the app as an embedded tarball and a call to main. Edit installer/setup-head.sh.

set -eu

APP_DIR=/opt/tally
DATA_DIR_DEFAULT=/var/lib/tally
CONF=/etc/conf.d/tally
INIT=/etc/init.d/tally
CRON=/etc/periodic/hourly/tally-sync
LOG=/var/log/tally.log

say() {
	printf '%s\n' "$*"
}

die() {
	printf 'setup-tally: %s\n' "$*" >&2
	exit 1
}

# One setting per line: NAME|default|comment. Defaults may not contain a single quote.
settings_table() {
	cat <<'TABLE'
PORT|8795|Port the web app listens on.
BIND|0.0.0.0|Address the web app listens on.
DATA_DIR|/var/lib/tally|Where the ledger is kept.
ANTHROPIC_ADMIN_KEY||Admin key from the Claude Console. It can manage the whole organization.
ANTHROPIC_BASE_URL|https://api.anthropic.com|Where the Admin API is.
CREDIT_USD|100|The monthly API credit, in USD.
CYCLE_DAY|1|Day of the month the credit renews, 1 to 31.
TZ|UTC|Time zone that days and cycles start in, such as America/New_York.
APP_ALIASES||Merges keys into one app: comma-separated key-name=app pairs.
APP_BUDGETS||Soft budget per app and credit cycle: comma-separated app=usd pairs.
CF_TEAM_DOMAIN||Cloudflare Access team domain, such as example.cloudflareaccess.com.
CF_AUD||Audience tag of the Cloudflare Access application.
ALLOWED_EMAILS||Comma-separated emails allowed through Access. Empty allows all that Access lets in.
LAN_CIDRS|127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16|Networks that need no login.
LAN_HOSTS||Comma-separated local hostnames that LAN devices may use for tally.
API_TOKEN||Bearer token for scripts. Empty turns token access off.
MCP_TOKEN||Bearer tokens for the MCP endpoint, comma-separated. Empty turns it off.
ALERT_THRESHOLDS|50,80,100|Percentages of the credit that raise an alert, comma-separated.
ANOMALY_MULTIPLE|3|An app is flagged above this many times its median day.
ANOMALY_MIN_USD|1.00|A day under this many USD is never flagged.
ALERT_NEW_USAGE|1|Alerts for new keys, new models, and spend on inactive keys: 1 on, 0 off.
HA_URL||Home Assistant for notifications, such as http://homeassistant.example:8123.
HA_TOKEN||Home Assistant long-lived access token.
HA_NOTIFY_SERVICE||Notify service without "notify.", such as mobile_app_phone.
TABLE
}

has_setting() {
	grep -Eq "^[[:space:]]*(export[[:space:]]+)?$1=" "$CONF"
}

write_conf() {
	if [ ! -e "$CONF" ]; then
		(
			umask 077
			cat >"$CONF" <<'HEAD'
# Settings for tally: the web app and the hourly sync both read this file.
# It is a shell script, so keep values in single quotes.
# After a change: rc-service tally restart
HEAD
		)
	elif [ -n "$(tail -c 1 "$CONF")" ]; then
		echo >>"$CONF" # the last line had no line ending
	fi
	settings_table | while IFS='|' read -r name default comment; do
		has_setting "$name" || printf "\n# %s\n%s='%s'\n" "$comment" "$name" "$default" >>"$CONF"
	done
	chown root:tally "$CONF"
	chmod 0640 "$CONF"
}

write_init() {
	cat >"$INIT" <<'SCRIPT'
#!/sbin/openrc-run
# Written by setup-tally.sh; changes are lost when it runs again.

# OpenRC reads conf.d without exporting it, and the app takes its settings from the
# environment, so read it once more with everything exported.
set -a
. /etc/conf.d/tally
set +a

name="tally"
description="Ledger of Claude API spend"
supervisor=supervise-daemon
command=/usr/bin/gunicorn
command_args="--workers 1 --threads 2 --bind ${BIND:-0.0.0.0}:${PORT:-8795} 'tally.app:create_app()'"
command_user=tally:tally
directory=/opt/tally
output_log=/var/log/tally.log
error_log=/var/log/tally.log
respawn_delay=5

depend() {
	need net
	after firewall
}

start_pre() {
	checkpath -f -m 0640 -o tally:tally /var/log/tally.log
}
SCRIPT
	chmod 0755 "$INIT"
}

write_cron() {
	cat >"$CRON" <<'SCRIPT'
#!/bin/sh
# Written by setup-tally.sh; changes are lost when it runs again.
set -a
. /etc/conf.d/tally
set +a
cd /opt/tally || exit 1
# su without "-" keeps the environment, so the Admin key is never in an argument list.
exec su -s /bin/sh tally -c 'exec python3 -m tally sync' >>/var/log/tally.log 2>&1
SCRIPT
	chmod 0755 "$CRON"
}

create_user() {
	grep -q '^tally:' /etc/group || addgroup -S tally
	grep -q '^tally:' /etc/passwd ||
		adduser -S -D -H -h "$DATA_DIR_DEFAULT" -s /sbin/nologin -G tally -g tally tally
}

install_app() {
	# Unpack beside the old copy and swap, so files dropped by a new version go away and a
	# failed unpack leaves the running version alone.
	rm -rf "$APP_DIR.new"
	mkdir -m 0755 "$APP_DIR.new"
	payload >"$APP_DIR.new/payload.tar"
	# -m: the tarball's timestamps are all fixed; use the time of the install.
	tar -xmf "$APP_DIR.new/payload.tar" -C "$APP_DIR.new"
	rm "$APP_DIR.new/payload.tar"
	chown -R root:root "$APP_DIR.new"
	rm -rf "$APP_DIR"
	mv "$APP_DIR.new" "$APP_DIR"
}

create_dirs() {
	data_dir=$(setting DATA_DIR)
	[ -d "$data_dir" ] || mkdir -p "$data_dir"
	chown tally:tally "$data_dir"
	chmod 0700 "$data_dir"
	[ -e "$LOG" ] || : >"$LOG"
	chown tally:tally "$LOG"
	chmod 0640 "$LOG"
}

# Print one setting as the services will see it.
setting() (
	# shellcheck disable=SC1090
	. "$CONF"
	eval "printf '%s' \"\${$1:-}\""
)

start_services() {
	rc-update add crond default
	rc-update add tally default
	rc-service crond status >/dev/null 2>&1 || rc-service crond start
	rc-service tally restart
}

check_health() {
	port=$(setting PORT)
	bind=$(setting BIND)
	case "$bind" in
	'' | 0.0.0.0) bind=127.0.0.1 ;;
	esac
	url="http://$bind:${port:-8795}/healthz"
	tries=0
	until wget -q -T 5 -O /dev/null "$url"; do
		tries=$((tries + 1))
		[ "$tries" -lt 15 ] || die "no answer from $url; see $LOG"
		sleep 1
	done
	say "tally is running: $url answers."
}

print_unset() {
	settings_table | while IFS='|' read -r name default comment; do
		if [ -z "$default" ] && [ -z "$(setting "$name")" ]; then
			say "  $name: $comment"
		fi
	done
}

main() {
	[ "$(id -u)" -eq 0 ] || die "run this as root"
	[ -f /etc/alpine-release ] || die "this installer is for Alpine Linux"
	umask 022

	say "Installing packages"
	apk add python3 py3-flask py3-gunicorn py3-jwt py3-cryptography tzdata

	create_user
	install_app
	write_conf
	create_dirs
	write_init
	write_cron
	start_services
	check_health

	say "Still unset in $CONF (only ANTHROPIC_ADMIN_KEY is required):"
	print_unset
	say "After editing it: rc-service tally restart, then run $CRON for a first sync."
}
