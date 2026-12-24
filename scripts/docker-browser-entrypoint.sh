#!/bin/bash
set -eu

mkdir -p /data/.cache/fpgen

# Xvfb picks a free display and reports its number once it accepts connections.
if ! read -r -t 10 display < <(Xvfb -displayfd 1 -screen 0 1920x1080x24 -nolisten tcp); then
    echo "Xvfb did not start within 10 seconds" >&2
    exit 1
fi

export DISPLAY=":$display"
exec "$@"
