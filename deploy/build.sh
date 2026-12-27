#!/bin/sh
# Builds one release for ha-deploy's release mode (deploy/app.toml names this as `build`).
#
# ha-deploy runs it as an unprivileged user in a read-only export of the commit, and installs
# what it puts in $HADEPLOY_OUT as /opt/tally/releases/<sha>. ha-deploy itself adds COMMIT, the
# init script, and the cron script. There is no venv: tally runs on Alpine's own packages.
set -eu
: "${HADEPLOY_OUT:?run by ha-deploy, or set HADEPLOY_OUT to an empty directory}"
cp -R LICENSE tally "$HADEPLOY_OUT/"
