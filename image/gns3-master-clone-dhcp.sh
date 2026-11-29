#!/bin/sh
# Installs the boot unit "ginn-clone-network" in the GNS3 master VM (run once, as root, inside the master):
#
#     scp gns3-master-clone-dhcp.sh gns3@10.20.20.188:/tmp/ && ssh -t gns3@10.20.20.188 'sudo sh /tmp/gns3-master-clone-dhcp.sh'
#
# The master keeps its static address. Only a VM whose hypervisor sets the guestinfo key "guestinfo.ginn.network" to "dhcp"
# (the work copy that gns3_master_export.py exports) gets its network configuration switched to DHCP at boot; the unit then sets
# "guestinfo.ginn.network.done" to "ok" (or "error: ...") so the export knows it can continue. Without the key the unit does
# nothing, so the master is not touched by it. The static configuration is moved to /var/lib/ginn-clone/netplan-original.
set -eu

if [ "$(id -u)" != "0" ]; then
    echo "run this as root (sudo sh $0)" >&2
    exit 1
fi
if ! command -v netplan >/dev/null 2>&1; then
    echo "netplan is not installed here; this unit only knows netplan" >&2
    exit 1
fi
if ! command -v vmware-rpctool >/dev/null 2>&1 && ! command -v vmtoolsd >/dev/null 2>&1; then
    echo "open-vm-tools is not installed here; the unit needs it to read the key" >&2
    exit 1
fi

cat > /usr/local/sbin/ginn-clone-network <<'SCRIPT'
#!/bin/sh
# Switches the network configuration to DHCP when (and only when) guestinfo.ginn.network is "dhcp".
set -u

rpc_get() { # key
    if command -v vmware-rpctool >/dev/null 2>&1; then
        vmware-rpctool "info-get $1" 2>/dev/null
    else
        vmtoolsd --cmd "info-get $1" 2>/dev/null
    fi
}
rpc_set() { # key value
    if command -v vmware-rpctool >/dev/null 2>&1; then
        vmware-rpctool "info-set $1 $2" >/dev/null 2>&1
    else
        vmtoolsd --cmd "info-set $1 $2" >/dev/null 2>&1
    fi
}

[ "$(rpc_get guestinfo.ginn.network || true)" = "dhcp" ] || exit 0

dir=${GINN_NETPLAN_DIR:-/etc/netplan} # the override is for the tests
mark=$dir/99-ginn-dhcp.yaml
keep=${GINN_KEEP_DIR:-/var/lib/ginn-clone/netplan-original}
fail() {
    echo "ginn-clone-network: $1" >&2
    rpc_set guestinfo.ginn.network.done "error: $1"
    exit 1
}

if [ ! -e "$mark" ]; then
    mkdir -p "$keep" || fail "cannot create $keep"
    for file in "$dir"/*.yaml; do
        [ -e "$file" ] || continue
        mv "$file" "$keep"/ || fail "cannot move $file"
    done
    cat > "$mark" <<'EOF'
network:
  version: 2
  renderer: networkd
  ethernets:
    ginn-nic:
      match:
        name: "e*"
      dhcp4: true
      dhcp-identifier: mac
EOF
    chmod 600 "$mark"
    netplan generate || fail "netplan generate failed"
fi
rpc_set guestinfo.ginn.network.done ok
SCRIPT
chmod 755 /usr/local/sbin/ginn-clone-network

cat > /etc/systemd/system/ginn-clone-network.service <<'UNIT'
[Unit]
Description=Switch to DHCP when the hypervisor marks this VM as a template copy
DefaultDependencies=no
After=local-fs.target systemd-remount-fs.service
Before=sysinit.target network-pre.target systemd-networkd.service
Wants=network-pre.target
ConditionVirtualization=vmware

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/ginn-clone-network

[Install]
WantedBy=sysinit.target
UNIT

systemctl daemon-reload
systemctl enable ginn-clone-network.service
# Without the key this is a no-op; it proves the unit and the key lookup work.
systemctl start ginn-clone-network.service
systemctl --no-pager status ginn-clone-network.service | head -8 || true
echo
echo "installed. Netplan files now: $(ls /etc/netplan | tr '\n' ' ')"
echo "(unchanged: the master keeps its static configuration)"
