#!/bin/sh
# CI: rehearse ha-deploy's release mode with tally and the real deployer, in a throwaway Alpine
# container of the deploy host's release.
#
#   docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/deploy/rehearse.sh
#
# It tests the commit that is checked out, not uncommitted changes, and needs a plain clone:
#   0. runs the installer, and leaves a marker in the settings and in the data
#   1. adopts A, the commit under test, over that install
#   2. deploys B, a good change
#   3. deploys C, which cannot start, and sees the deployer put B back by itself
#   4. removes what the plain install left, and runs the installer again, which must leave the
#      releases and the running service alone
# After each of 1 to 4, the hourly sync has to run from the release, with the settings.
# Prints "ALL OK" last. It cannot show OpenRC as PID 1, the real network, or the real data.
#
# START=/path/to/setup-tally.sh begins with an older installer instead of the commit's own.
set -eu

# The ha-deploy commit this was written against. Bump it with the contract.
HA_DEPLOY_REPO=https://github.com/SDNick484/ha-deploy
HA_DEPLOY_SHA=d85daeb0a1eb6512204fa20253b60cba729acc75

DEST=/opt/tally
CONF=/etc/conf.d/tally
DATA=/var/lib/tally
LOG=/var/log/tally.log
SYNC=/etc/periodic/hourly/tally-sync
URL=http://127.0.0.1:8795
CHECKOUT=/srv/apps/tally
ORIGIN=/srv/origin/tally.git
WORK=/srv/origin/work
STATE=/var/lib/ha-deploy-status/tally.json
FAKE_KEY=sk-ant-admin01-made-up-for-the-rehearsal

step() { printf '\n==== %s\n' "$*"; }
ok() { printf 'ok: %s\n' "$*"; }
fail() {
	printf '\nFAIL: %s\n' "$*" >&2
	echo "::error title=Release rehearsal failed::$*"
	# shellcheck disable=SC2012 # the newest two by time; ha-deploy names them
	for f in $(ls -t /var/log/ha-deploy/tally/*.log 2>/dev/null | head -n 2) "$LOG" "$STATE"; do
		[ -f "$f" ] && { printf '\n---- %s\n' "$f"; tail -n 60 "$f"; }
	done
	exit 1
}
as_deploy() { su -s /bin/sh deploy -c "cd / && $*"; }
git_deploy() { as_deploy "git -c user.name=Rehearsal -c user.email=rehearsal@example.com $*"; }
health_commit() {
	wget -q -T 5 -O - $URL/healthz 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit") or "")' 2>/dev/null || true
}
reports() { # reports COMMIT WHEN
	for _ in $(seq 100); do
		[ "$(health_commit)" = "$1" ] && return 0
		sleep 0.2
	done
	fail "$2, /healthz reports '$(health_commit)' and not $1"
}
state() { python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$STATE" "$1"; }
server_pid() { pgrep -o -u tally -f 'gunicorn.*tally.app' || true; }
kept() {
	grep -q '^# rehearsal marker$' $CONF || fail "$1 lost the marker in $CONF"
	[ "$(cat $DATA/marker)" = marker ] || fail "$1 lost the marker in $DATA"
}
# The API address in the settings is an empty web server, so a sync that has its settings says
# that it was answered 404, and one that lost them says that it is not configured.
syncs() {
	: >$LOG
	if $SYNC; then fail "$1, a sync without the real API reported success"; fi
	grep -q 'tally.sync.*404' $LOG || fail "$1, the sync did not ask the API in the settings"
	if grep -q 'not configured' $LOG; then fail "$1, the sync did not get the settings"; fi
	if grep -q "$FAKE_KEY" $LOG; then fail "$1, the Admin key is in $LOG"; fi
	[ "$(stat -c %U $LOG $DATA/tally.db | sort -u)" = tally ] || fail "$1, the sync ran as another user"
}
releases() {
	readlink $DEST/current
	find $DEST/releases -exec stat -c '%n %F %s %Y %a %U:%G' {} + | sort
}

step "What the host already has"
apk add --no-cache alpine-base git python3 >/dev/null
printf 'rc_sys="docker"\nrc_provide="loopback net"\n' >>/etc/rc.conf
mkdir -p /run/openrc && touch /run/openrc/softlevel
git config --system --add safe.directory '*'

step "ha-deploy"
git clone -q "$HA_DEPLOY_REPO" /usr/local/src/ha-deploy
git -C /usr/local/src/ha-deploy -c advice.detachedHead=false checkout -q "$HA_DEPLOY_SHA"
sh /usr/local/src/ha-deploy/install.sh >/tmp/install.log 2>&1 || {
	cat /tmp/install.log
	fail "ha-deploy's install.sh failed"
}
as_deploy "ha-deploy manifest-check /src/deploy/app.toml" || fail "deploy/app.toml is not valid"

step "The repo: A is the commit under test, B is a good change, C cannot start"
A=$(git -C /src rev-parse HEAD)
install -d -o deploy -g deploy /srv/origin /srv/apps
git clone -q --bare file:///src "$ORIGIN"
chown -R deploy:deploy "$ORIGIN"
git_deploy "clone -q $ORIGIN $WORK"
git_deploy "-C $WORK checkout -q -B main $A"
as_deploy "echo '# rehearsal: release B' >>$WORK/tally/app.py"
git_deploy "-C $WORK commit -q -am B"
B=$(as_deploy "git -C $WORK rev-parse HEAD")
as_deploy "echo 'raise RuntimeError(\"rehearsal: release C cannot start\")' >>$WORK/tally/app.py"
git_deploy "-C $WORK commit -q -am C"
C=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q -f $ORIGIN $A:refs/heads/main"
git_deploy "clone -q -b main $ORIGIN $CHECKOUT"
# ha-deploy's root helper fetches the repo from GitHub. This serves that address from here.
git config --system "url.file://$ORIGIN.insteadOf" https://github.com/SDNick484/tally.git
echo "A=$A B=$B C=$C"

step "0. The installer"
sh "${START:-/src/dist/setup-tally.sh}" >/tmp/setup.log 2>&1 || {
	cat /tmp/setup.log
	fail "the installer failed"
}
sed -i "s|^ANTHROPIC_ADMIN_KEY=.*|ANTHROPIC_ADMIN_KEY='$FAKE_KEY'|" $CONF
sed -i "s|^ANTHROPIC_BASE_URL=.*|ANTHROPIC_BASE_URL='http://127.0.0.1:9999'|" $CONF
mkdir -p /tmp/empty
python3 -m http.server --bind 127.0.0.1 --directory /tmp/empty 9999 >/dev/null 2>&1 &
echo '# rehearsal marker' >>$CONF
echo marker >$DATA/marker
chown tally:tally $DATA/marker
rc-service tally restart >/dev/null
syncs "after the installer"
ok "tally runs from $DEST"

step "1. Adopt A"
cat >/etc/ha-deploy/projects.conf <<REG
tally name="tally" mode=release repo=SDNick484/tally src=$CHECKOUT dest=$DEST service=tally user=tally health=$URL/healthz checks="release"
REG
/opt/ha-deploy/bin/ha-deploy-root sync-doas
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml --project tally" ||
	fail "deploy/app.toml is outside the registry's pins"
as_deploy "ha-deploy adopt tally --sha $A" || fail "adopt failed"
reports "$A" "after adopt"
[ "$(state result)" = adopted ] || fail "the result of adopt is $(state result)"
cmp -s /etc/init.d/tally /src/deploy/tally.initd || fail "adopt did not install the init script"
grep -q 'current/deploy/sync.sh' $SYNC || fail "adopt did not replace $SYNC"
syncs "after adopt"
kept adopt
ok "A runs from its release, and the data and settings are as they were"

step "2. Deploy B"
git_deploy "-C $WORK push -q $ORIGIN $B:refs/heads/main"
as_deploy "ha-deploy run tally deploy" >/dev/null || fail "the deploy of B failed"
reports "$B" "after the deploy of B"
syncs "after the deploy of B"
kept "the deploy of B"
ok "B runs"

step "3. Deploy C, which cannot start"
git_deploy "-C $WORK push -q $ORIGIN $C:refs/heads/main"
if as_deploy "ha-deploy run tally deploy" >/dev/null; then fail "the deploy of C reported success"; fi
reports "$B" "after the rollback"
[ "$(state result)" = rolled_back ] || fail "the result of C is $(state result)"
syncs "after the rollback"
kept "the rollback"
ok "B is back by itself"

step "4. Without the plain install's files, and the installer once more"
rm -rf $DEST/tally $DEST/deploy $DEST/LICENSE
rc-service tally restart >/dev/null
reports "$B" "with only the releases in $DEST"
before=$(releases)
pid=$(server_pid)
[ -n "$pid" ] || fail "found no running gunicorn"
sed -i '/^CYCLE_DAY=/d' $CONF
sh /src/dist/setup-tally.sh >/tmp/setup.log 2>&1 || {
	cat /tmp/setup.log
	fail "the installer failed on an adopted host"
}
[ "$(releases)" = "$before" ] || fail "the installer changed the releases"
for leftover in tally deploy LICENSE; do
	[ ! -e $DEST/$leftover ] || fail "the installer unpacked $leftover into $DEST"
done
[ "$(server_pid)" = "$pid" ] || fail "the installer restarted the service"
[ "$(grep -c '^CYCLE_DAY=' $CONF)" = 1 ] || fail "the installer did not add the missing setting"
grep -q 'current/deploy/sync.sh' $SYNC || fail "the installer replaced $SYNC"
syncs "after the installer ran again"
kept "the installer"
ok "the installer left the releases and the running service alone"

rc-service tally stop >/dev/null || fail "tally does not stop"
printf '\nALL OK\n'
