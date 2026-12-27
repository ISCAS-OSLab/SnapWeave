#!/bin/bash
set -euo pipefail

mkdir -p /run/dbus /run/user/1000 /tmp/.X11-unix
chown user:user /run/user/1000
chmod 700 /run/user/1000
chmod 1777 /tmp/.X11-unix
# These paths belong to this fresh guest, never to an existing host session.
rm -f /run/dbus/pid /run/user/1000/bus /tmp/.X0-lock /tmp/.X11-unix/X0
dbus-daemon --system --fork --nopidfile
/lib/systemd/systemd-logind > /tmp/cube-logind.log 2>&1 &
login_ready=false
for attempt in {1..100}; do
    if dbus-send --system --dest=org.freedesktop.login1 --print-reply \
        /org/freedesktop/login1 org.freedesktop.DBus.Peer.Ping >/dev/null 2>&1; then
        login_ready=true
        break
    fi
    sleep 0.2
done
if ! "$login_ready"; then
    cat /tmp/cube-logind.log >&2
    exit 1
fi
Xvfb :0 -screen 0 1920x1080x24 -ac -noreset -nolisten tcp \
    > /tmp/cube-xvfb.log 2>&1 &
display_ready=false
for attempt in {1..100}; do
    if xdpyinfo -display :0 >/dev/null 2>&1; then
        display_ready=true
        break
    fi
    sleep 0.2
done
if ! "$display_ready"; then
    cat /tmp/cube-xvfb.log >&2
    exit 1
fi
runuser -u user -- dbus-daemon --session \
    --address=unix:path=/run/user/1000/bus --fork --nopidfile
runuser -u user -- env DISPLAY=:0 HOME=/home/user \
    XDG_RUNTIME_DIR=/run/user/1000 \
    DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
    GNOME_SHELL_SESSION_MODE=ubuntu XDG_CURRENT_DESKTOP=ubuntu:GNOME \
    XDG_SESSION_TYPE=x11 \
    gnome-session --session=ubuntu --builtin \
    > /tmp/cube-gnome-session.log 2>&1 &
exec /usr/bin/envd
