"""Demo mode: generates realistic fake MikroTik RouterOS configs without SSH."""

import json
import os
from datetime import datetime, timezone

DEMO_DEVICE_NAME = "Demo MikroTik hAP ac2"
DEMO_DEVICE_TYPE = "mikrotik_routeros"
DEMO_DEVICE_HOST = "192.168.88.1"

_STATE_PATH = os.path.join(os.path.expanduser("~/.configstash"), "demo_state.json")

# ── Optional firewall rules pool ───────────────────────────────────────────────
# Each entry is inserted verbatim into the /ip firewall filter section.

_OPTIONAL_RULES: list[str] = [
    # 0
    (
        "add action=add-src-to-address-list address-list=ssh-attackers-stage1 \\\n"
        "    address-list-timeout=1m chain=input comment=\"SSH brute-force: stage 1\" \\\n"
        "    connection-state=new dst-port=22 protocol=tcp"
    ),
    # 1
    (
        "add action=drop chain=input comment=\"SSH brute-force: drop stage 2\" \\\n"
        "    src-address-list=ssh-attackers-stage1"
    ),
    # 2
    (
        "add action=accept chain=input comment=\"allow Winbox from management VLAN only\" \\\n"
        "    dst-port=8291 in-interface=vlan10-mgmt protocol=tcp"
    ),
    # 3
    (
        "add action=drop chain=input comment=\"block Winbox from WAN\" \\\n"
        "    dst-port=8291 in-interface-list=WAN protocol=tcp"
    ),
    # 4
    (
        "add action=drop chain=forward comment=\"block IoT internet access\" \\\n"
        "    in-interface=vlan30-iot out-interface-list=WAN"
    ),
    # 5
    (
        "add action=accept chain=forward comment=\"allow IoT NTP only\" \\\n"
        "    dst-port=123 in-interface=vlan30-iot out-interface-list=WAN protocol=udp"
    ),
    # 6
    (
        "add action=drop chain=forward comment=\"isolate IoT from servers VLAN\" \\\n"
        "    dst-address=10.10.20.0/24 in-interface=vlan30-iot"
    ),
    # 7
    (
        "add action=add-src-to-address-list address-list=port-scanners \\\n"
        "    address-list-timeout=2w chain=input comment=\"detect port scanners\" \\\n"
        "    protocol=tcp psd=21,3s,3,1"
    ),
]

# Each set is active optional rule indices for run_count % 4.
# Transitions deliberately show 2 changes each time.
_ACTIVE_SETS: list[frozenset[int]] = [
    frozenset({0, 1, 2, 3}),   # run 0: SSH brute-force + Winbox rules
    frozenset({0, 2, 3, 4}),   # run 1: removed 1; added 4 (IoT internet block)
    frozenset({0, 2, 4, 5}),   # run 2: removed 3; added 5 (IoT NTP allow)
    frozenset({2, 4, 5, 6}),   # run 3: removed 0; added 6 (IoT VLAN isolation)
]


def _load_state() -> dict:
    if os.path.exists(_STATE_PATH):
        with open(_STATE_PATH) as f:
            return json.load(f)
    return {"run_count": 0}


def _save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(_STATE_PATH), exist_ok=True)
    with open(_STATE_PATH, "w") as f:
        json.dump(state, f)


def generate_config(run_count: int) -> str:
    now = datetime.now(timezone.utc).strftime("%b/%d/%Y %H:%M:%S")
    active = _ACTIVE_SETS[run_count % len(_ACTIVE_SETS)]
    optional_block = "\n".join(
        _OPTIONAL_RULES[i] for i in sorted(active)
    )

    return f"""\
# {now} by RouterOS 7.14.2
# software id = HAP2-AC2X
#
# model = RBD52G-5HacD2HnD
# serial number = HEX{(0xA0B1C2 + run_count * 7):06X}
/interface bridge
add admin-mac=D4:01:C3:AB:CD:EF auto-mac=no comment=defconf name=bridge
/interface wireless
set [ find default-name=wlan1 ] band=2ghz-b/g/n channel-width=20/40mhz-XX \\
    country=no_country_set disabled=no distance=indoors frequency=auto \\
    installation=indoor mode=ap-bridge ssid=ConfigStash-Demo-2G \\
    station-roaming=enabled wireless-protocol=802.11 wps-mode=disabled
set [ find default-name=wlan2 ] band=5ghz-a/n/ac channel-width=20/40/80mhz-XXXX \\
    country=no_country_set disabled=no distance=indoors frequency=auto \\
    installation=indoor mode=ap-bridge ssid=ConfigStash-Demo-5G \\
    station-roaming=enabled wireless-protocol=802.11 wps-mode=disabled
/interface vlan
add interface=bridge name=vlan10-mgmt vlan-id=10
add interface=bridge name=vlan20-servers vlan-id=20
add interface=bridge name=vlan30-iot vlan-id=30
/interface list
add comment=defconf name=WAN
add comment=defconf name=LAN
/interface list member
add interface=ether1 list=WAN
add interface=bridge list=LAN
add interface=vlan10-mgmt list=LAN
add interface=vlan20-servers list=LAN
add interface=vlan30-iot list=LAN
/interface bridge port
add bridge=bridge comment=defconf interface=ether2
add bridge=bridge comment=defconf interface=ether3
add bridge=bridge comment=defconf interface=ether4
add bridge=bridge comment=defconf interface=ether5
add bridge=bridge comment=defconf interface=wlan1
add bridge=bridge comment=defconf interface=wlan2
/ip pool
add name=dhcp ranges=192.168.88.10-192.168.88.254
add name=pool-vlan10 ranges=10.10.10.10-10.10.10.254
add name=pool-vlan20 ranges=10.10.20.10-10.10.20.254
add name=pool-vlan30 ranges=10.10.30.10-10.10.30.254
/ip dhcp-server
add address-pool=dhcp interface=bridge lease-time=1d name=defconf
add address-pool=pool-vlan10 disabled=no interface=vlan10-mgmt lease-time=12h name=dhcp-mgmt
add address-pool=pool-vlan20 disabled=no interface=vlan20-servers lease-time=1d name=dhcp-servers
add address-pool=pool-vlan30 disabled=no interface=vlan30-iot lease-time=6h name=dhcp-iot
/ip address
add address=192.168.88.1/24 comment=defconf interface=bridge network=192.168.88.0
add address=10.10.10.1/24 comment="Management VLAN" interface=vlan10-mgmt network=10.10.10.0
add address=10.10.20.1/24 comment="Servers VLAN" interface=vlan20-servers network=10.10.20.0
add address=10.10.30.1/24 comment="IoT VLAN" interface=vlan30-iot network=10.10.30.0
/ip dhcp-client
add comment=defconf interface=ether1
/ip dhcp-server network
add address=192.168.88.0/24 comment=defconf dns-server=192.168.88.1,8.8.8.8 \\
    gateway=192.168.88.1 netmask=24
add address=10.10.10.0/24 dns-server=10.10.10.1 gateway=10.10.10.1 netmask=24
add address=10.10.20.0/24 dns-server=10.10.20.1 gateway=10.10.20.1 netmask=24
add address=10.10.30.0/24 dns-server=8.8.8.8,8.8.4.4 gateway=10.10.30.1 netmask=24
/ip dns
set allow-remote-requests=yes max-udp-packet-size=4096 servers=8.8.8.8,1.1.1.1
/ip dns static
add address=192.168.88.1 comment=Router name=router.lan
add address=10.10.20.10 comment="Main web server" name=server1.lan
add address=10.10.20.11 comment="Database server" name=db1.lan
/ip firewall address-list
add address=192.168.88.0/24 list=LAN
add address=10.10.0.0/16 list=LAN
add address=0.0.0.0/8 list=RFC6890
add address=10.0.0.0/8 list=RFC6890
add address=172.16.0.0/12 list=RFC6890
add address=192.168.0.0/16 list=RFC6890
add address=198.18.0.0/15 list=RFC6890
add address=198.51.100.0/24 list=RFC6890
add address=203.0.113.0/24 list=RFC6890
add address=100.64.0.0/10 list=RFC6890
/ip firewall filter
add action=accept chain=input comment="defconf: accept established,related,untracked" \\
    connection-state=established,related,untracked
add action=drop chain=input comment="defconf: drop invalid" connection-state=invalid
add action=accept chain=input comment="defconf: accept ICMP" protocol=icmp
add action=accept chain=input comment="defconf: accept to local loopback" dst-address=127.0.0.1
add action=accept chain=input comment="allow management from VLAN10" \\
    in-interface=vlan10-mgmt
add action=drop chain=input comment="defconf: drop all not coming from LAN" \\
    in-interface-list=!LAN
add action=accept chain=forward comment="defconf: accept in ipsec policy" ipsec-policy=in,ipsec
add action=accept chain=forward comment="defconf: accept out ipsec policy" ipsec-policy=out,ipsec
add action=fasttrack-connection chain=forward comment="defconf: fasttrack" \\
    connection-state=established,related hw-offload=yes
add action=accept chain=forward comment="defconf: accept established,related,untracked" \\
    connection-state=established,related,untracked
add action=drop chain=forward comment="defconf: drop invalid" connection-state=invalid
add action=drop chain=forward comment="defconf: drop all from WAN not DSTNATed" \\
    connection-nat-state=!dstnat connection-state=new in-interface-list=WAN
{optional_block}
/ip firewall nat
add action=masquerade chain=srcnat comment="defconf: masquerade" \\
    ipsec-policy=out,none out-interface-list=WAN
add action=dst-nat chain=dstnat comment="port forward: HTTP to web server" \\
    dst-port=80 in-interface-list=WAN protocol=tcp \\
    to-addresses=10.10.20.10 to-ports=80
add action=dst-nat chain=dstnat comment="port forward: HTTPS to web server" \\
    dst-port=443 in-interface-list=WAN protocol=tcp \\
    to-addresses=10.10.20.10 to-ports=443
/ip route
add disabled=no dst-address=0.0.0.0/0 gateway=ether1 routing-table=main
/system clock
set time-zone-name=Europe/Moscow
/system identity
set name=Demo-hAP-ac2
/system logging
add action=memory topics=firewall
add action=memory topics=dhcp
/system ntp client
set enabled=yes
/system ntp client servers
add address=0.pool.ntp.org
add address=1.pool.ntp.org
/system resource
set cpu-frequency=880MHz total-memory=128.0MiB
/tool mac-server
set allowed-interface-list=LAN
/tool mac-server mac-winbox
set allowed-interface-list=LAN
"""


def run_demo(api_url: str, token: str) -> tuple[str, str]:
    """
    Ensures demo device exists, generates config, returns (device_id, config).
    Increments local run_count for next call.
    """
    import requests

    api_url = api_url.rstrip("/")
    headers = {"X-Agent-Token": token}

    # 1. Find or create demo device
    resp = requests.post(
        f"{api_url}/api/v1/agents/ensure-device",
        json={
            "name": DEMO_DEVICE_NAME,
            "device_type": DEMO_DEVICE_TYPE,
            "host": DEMO_DEVICE_HOST,
            "port": 22,
            "tags": {"demo": "true", "model": "RBD52G-5HacD2HnD"},
        },
        headers=headers,
        timeout=15,
    )
    resp.raise_for_status()
    device_id = resp.json()["device_id"]

    # 2. Load state, generate config
    state = _load_state()
    run_count = state.get("run_count", 0)
    config = generate_config(run_count)

    # 3. Save incremented state
    state["run_count"] = run_count + 1
    _save_state(state)

    return device_id, config
