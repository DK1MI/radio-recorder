#!/bin/sh
# Runs as root only long enough to make the volumes writable, then drops to PUID:PGID
# so recordings on the host belong to your user.
set -e
mkdir -p "$DATA_DIR" "$RECORDINGS_DIR"
if [ "$(id -u)" = "0" ]; then
  chown -R "$PUID:$PGID" "$DATA_DIR"
  chown "$PUID:$PGID" "$RECORDINGS_DIR"
  [ -d "$RECORDINGS_DIR/.incomplete" ] && chown -R "$PUID:$PGID" "$RECORDINGS_DIR/.incomplete"
  exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
exec "$@"
