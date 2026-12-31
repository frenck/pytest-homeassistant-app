#!/bin/sh
# Connects to the Supervisor like Home Assistant does: with its socket, or over
# the network for versions that don't have that yet.
SOCKET=/run/supervisor/supervisor/core/supervisor.sock

if [ -S "${SOCKET}" ]; then
    exec socat STDIO "UNIX-CONNECT:${SOCKET}"
fi
exec socat STDIO TCP:172.30.32.2:80
