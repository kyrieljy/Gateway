#!/bin/sh
set -eu

if [ "${L1_WEB_AUTHORIZED:-false}" != "true" ]; then
    echo "Set L1_WEB_AUTHORIZED=true after confirming the planned use is permitted." >&2
    exit 1
fi

exec xvfb-run -a -s '-screen 0 1280x900x24 -nolisten tcp' sh -eu -c '
    vnc_pid=
    proxy_pid=
    cleanup() {
        [ -z "$proxy_pid" ] || kill "$proxy_pid" 2>/dev/null || true
        [ -z "$vnc_pid" ] || kill "$vnc_pid" 2>/dev/null || true
    }
    trap cleanup EXIT
    trap "exit 130" INT
    trap "exit 143" TERM
    x11vnc -display "$DISPLAY" -localhost -listen 127.0.0.1 -rfbport 5900 -forever -nopw &
    vnc_pid=$!
    websockify --web /usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900 &
    proxy_pid=$!
    python -m scripts.login_local
'
