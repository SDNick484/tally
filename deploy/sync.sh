#!/bin/sh
# The hourly sync under ha-deploy's release mode, which runs this as the tally user with an
# empty environment. After a plain install, the installer's own cron file does the same.
set -a
# shellcheck source=/dev/null
. /etc/conf.d/tally
set +a
# The release itself and not `current`, so that a sync never sees two releases.
cd "$(readlink -f /opt/tally/current)" || exit 1
exec python3 -m tally sync >>/var/log/tally.log 2>&1
