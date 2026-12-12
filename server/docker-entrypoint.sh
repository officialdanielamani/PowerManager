#!/bin/sh
# Starts as root only to make the data folder writable for the unprivileged user, then drops to it for good.
# (An existing ./instance folder of an older, root-run container is taken over once.)
set -e
UID_APP=10001
if [ "$(id -u)" = "0" ]; then
  dir="${POWERMANAGER_INSTANCE:-/app/instance}"
  mkdir -p "$dir"
  if [ -n "$(find "$dir" ! -user "$UID_APP" -print -quit)" ]; then
    chown -R "$UID_APP:$UID_APP" "$dir"
  fi
  exec setpriv --reuid="$UID_APP" --regid="$UID_APP" --clear-groups --no-new-privs "$@"
fi
exec "$@"
