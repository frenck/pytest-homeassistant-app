#!/bin/sh
# Runs the official Supervisor in a Docker of its own, so it can do anything it
# wants without the machine it runs on noticing.
set -e

# This is only reachable from the machine itself, and other containers on it. The mirror is
# a cache of Docker Hub, which itself only allows some downloads each hour. Docker still
# goes there for what the mirror doesn't have.
dockerd-entrypoint.sh dockerd \
    --host=unix:///run/docker.sock \
    --host=tcp://0.0.0.0:2375 \
    --tls=false \
    --registry-mirror=https://mirror.gcr.io \
    > /var/log/docker.log 2>&1 &

until docker info > /dev/null 2>&1; do
    if ! kill -0 "$!" 2> /dev/null; then
        cat /var/log/docker.log
        exit 1
    fi
    sleep 0.2
done

# Home Assistant shares its media with apps
mount --make-rshared /mnt/supervisor
mkdir -p /run/dbus /run/supervisor /run/udev
tr -d - < /proc/sys/kernel/random/uuid > /etc/machine-id

/network.sh

# This lets the tests use the API of the Supervisor. Apps on the network of the host
# share its ports with this, so it's one that no app has a use for.
socat TCP-LISTEN:2376,fork,reuseaddr EXEC:/connect.sh &

exec docker run \
    --rm \
    --name hassio_supervisor \
    --privileged \
    --security-opt apparmor=unconfined \
    --security-opt seccomp=unconfined \
    --volume /run/docker.sock:/run/docker.sock:rw \
    --volume /run/dbus:/run/dbus:ro \
    --volume /run/supervisor:/run/os:rw \
    --volume /run/udev:/run/udev:ro \
    --volume /mnt/supervisor:/data:rw \
    --volume /etc/machine-id:/etc/machine-id:ro \
    --env SUPERVISOR_MACHINE="${SUPERVISOR_MACHINE}" \
    --env SUPERVISOR_NAME=hassio_supervisor \
    --env SUPERVISOR_SHARE=/mnt/supervisor \
    "${SUPERVISOR_IMAGE}"
