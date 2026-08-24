import logging
import re
from dataclasses import dataclass

from configstash_agent.config import DeviceConfig

logger = logging.getLogger(__name__)

_DEVICE_COMMANDS: dict[str, str] = {
    "mikrotik_routeros": "/export",
    "ubiquiti_edgerouter": "show configuration",
    "ubiquiti_edgeswitch": "show running-config",
    "ubiquiti_unifiswitch": "show running-config",
    "cisco_ios": "show running-config",
    "cisco_xe": "show running-config",
    "cisco_nxos": "show running-config",
    "cisco_asa": "show running-config",
    "fortinet": "show full-configuration",
    "hp_procurve": "show running-config",
    "juniper_junos": "show configuration",
    "paloalto_panos": "show config running",
    "arista_eos": "show running-config",
    "linux": "cat /etc/network/interfaces",
}

# Volatile lines that change on every export with no config change. Left in,
# they would make each backup hash as "changed" (spurious saves + alerts).
# RouterOS: "# 2026-07-14 10:00:00 by RouterOS 7.15" header (also device time).
# EdgeSwitch/UniFi running-config headers: uptime / SNTP time comment lines.
_VOLATILE_LINE_RES: dict[str, list[re.Pattern[str]]] = {
    "mikrotik_routeros": [re.compile(r"^#[^\n]*by RouterOS[^\n]*\n?", re.MULTILINE)],
    "ubiquiti_edgeswitch": [
        re.compile(r"^![^\n]*(?:Up Time|Current Time|Synchronized Time)[^\n]*\n?", re.MULTILINE),
    ],
    "ubiquiti_unifiswitch": [
        re.compile(r"^![^\n]*(?:Up Time|Current Time|Synchronized Time)[^\n]*\n?", re.MULTILINE),
    ],
    "cisco_ios": [
        re.compile(r"^! Last configuration change at [^\n]*\n?", re.MULTILINE),
        re.compile(r"^! NVRAM config last updated at [^\n]*\n?", re.MULTILINE),
        re.compile(r"^! No configuration change since last restart[^\n]*\n?", re.MULTILINE),
        re.compile(r"^Current configuration : \d+ bytes\n?", re.MULTILINE),
        re.compile(r"^ntp clock-period \d+\n?", re.MULTILINE),
    ],
    "cisco_xe": [
        re.compile(r"^! Last configuration change at [^\n]*\n?", re.MULTILINE),
        re.compile(r"^! NVRAM config last updated at [^\n]*\n?", re.MULTILINE),
        re.compile(r"^Current configuration : \d+ bytes\n?", re.MULTILINE),
        re.compile(r"^ntp clock-period \d+\n?", re.MULTILINE),
    ],
    "cisco_nxos": [
        re.compile(r"^!Time:[^\n]*\n?", re.MULTILINE),
        re.compile(r"^!Running configuration last done at:[^\n]*\n?", re.MULTILINE),
    ],
    "cisco_asa": [
        re.compile(r"^: Written by [^\n]*\n?", re.MULTILINE),
        re.compile(r"^: Saved\n?", re.MULTILINE),
        re.compile(r"^ASA Version [^\n]*\n?", re.MULTILINE),
    ],
    "fortinet": [
        re.compile(r"^#config-version=[^\n]*\n?", re.MULTILINE),
        re.compile(r"^#conf_file_ver=[^\n]*\n?", re.MULTILINE),
        re.compile(r"^#buildno=[^\n]*\n?", re.MULTILINE),
        re.compile(r"^#global_vdom=[^\n]*\n?", re.MULTILINE),
    ],
    "hp_procurve": [
        re.compile(r"^; [A-Z].*Configuration Editor;[^\n]*\n?", re.MULTILINE),
        re.compile(r"^; Created on release[^\n]*\n?", re.MULTILINE),
    ],
    "juniper_junos": [
        re.compile(r"^## Last commit:[^\n]*\n?", re.MULTILINE),
        re.compile(r"^## Last changed:[^\n]*\n?", re.MULTILINE),
    ],
    "paloalto_panos": [],
    "arista_eos": [
        re.compile(r"^! Last configuration change at [^\n]*\n?", re.MULTILINE),
        re.compile(r"^! Startup-config last modified at [^\n]*\n?", re.MULTILINE),
    ],
    "linux": [],
}


def _strip_volatile_lines(config: str, device_type: str) -> str:
    for pattern in _VOLATILE_LINE_RES.get(device_type, []):
        config = pattern.sub("", config)
    return config


@dataclass
class CollectResult:
    device_name: str
    host: str
    success: bool
    config: str = ""
    error: str = ""
    lines: int = 0


def collect_device(device: DeviceConfig) -> CollectResult:
    command = _DEVICE_COMMANDS.get(device.device_type)
    if not command:
        return CollectResult(
            device_name=device.name,
            host=device.host,
            success=False,
            error=f"Unsupported device_type: {device.device_type}",
        )

    try:
        from netmiko import ConnectHandler
        from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException

        conn_params = {
            "device_type": device.device_type,
            "host": device.host,
            "username": device.username,
            "password": device.password,
            "port": device.port,
            "timeout": 30,
            "conn_timeout": 30,
            "banner_timeout": 30,
            "auth_timeout": 30,
        }

        with ConnectHandler(**conn_params) as conn:
            config = conn.send_command(command, read_timeout=60)

        config = _strip_volatile_lines(config, device.device_type)

        lines = len(config.splitlines())
        return CollectResult(
            device_name=device.name,
            host=device.host,
            success=True,
            config=config,
            lines=lines,
        )

    except Exception as e:
        # Catch all Netmiko exceptions (Timeout, Auth, etc.) — log and continue
        error_type = type(e).__name__
        error_msg = f"{error_type}: {e}"
        logger.error("[%s] Collection failed: %s", device.name, error_msg)
        return CollectResult(
            device_name=device.name,
            host=device.host,
            success=False,
            error=error_msg,
        )
