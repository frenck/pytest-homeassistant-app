#!/bin/sh
# The Supervisor gets what it knows about the network from NetworkManager, but
# ignores the kind of interface that containers have. So this gives it a VLAN with
# the same address. Nothing uses that, as its route comes last.
set -e

address=$(ip -4 -o address show eth0 | awk '{print $4}')
profile=/etc/NetworkManager/system-connections/lan0.nmconnection

cat > "${profile}" << EOF
[connection]
id=lan0
interface-name=lan0
type=vlan
uuid=7d5d1c1e-0c53-4d5c-9a5b-3f0f4f1c6a10

[vlan]
id=1
parent=eth0

[ipv4]
address1=${address%/*}/32
method=manual
route1=0.0.0.0/0,0.0.0.0,9999

[ipv6]
method=disabled
EOF
chmod 600 "${profile}"

dbus-daemon --system --fork

# It leaves interfaces alone until udev has seen them, unless it can't change these
unshare -m sh -c '
    mount -o rbind /sys /sys
    mount -o remount,ro,bind /sys /sys
    exec NetworkManager
'
