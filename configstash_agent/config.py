import os
from dataclasses import dataclass, field

import yaml

CONFIG_DIR = os.path.expanduser("~/.configstash")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.yaml")
PENDING_DIR = os.path.join(CONFIG_DIR, "pending")
STATUS_PATH = os.path.join(CONFIG_DIR, "status.json")
PID_PATH = os.path.join(CONFIG_DIR, "agent.pid")
LOG_PATH = os.path.join(CONFIG_DIR, "agent.log")


@dataclass
class DeviceConfig:
    name: str
    device_id: str
    host: str
    device_type: str
    username: str
    password: str
    port: int = 22


@dataclass
class AgentConfig:
    api_url: str
    agent_token: str
    devices: list[DeviceConfig] = field(default_factory=list)
    schedule: str = "0 */6 * * *"
    # Mask passwords/PSKs and public IPs in configs before upload.
    # Opting out means secrets in device output (e.g. EdgeOS pre-shared keys)
    # are stored in the cloud verbatim.
    sanitize_secrets: bool = True
    sanitize_public_ips: bool = True


def load_config(path: str = CONFIG_PATH) -> AgentConfig:
    with open(path) as f:
        data = yaml.safe_load(f)

    devices = [
        DeviceConfig(
            name=d["name"],
            device_id=d["device_id"],
            host=d["host"],
            device_type=d["device_type"],
            username=d["username"],
            password=d["password"],
            port=d.get("port", 22),
        )
        for d in data.get("devices", [])
    ]

    return AgentConfig(
        api_url=data["api_url"].rstrip("/"),
        agent_token=data["agent_token"],
        devices=devices,
        schedule=data.get("schedule", "0 */6 * * *"),
        sanitize_secrets=bool(data.get("sanitize_secrets", True)),
        sanitize_public_ips=bool(data.get("sanitize_public_ips", True)),
    )


def ensure_dirs() -> None:
    # 0700: config dir holds device credentials and the agent token
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    os.makedirs(PENDING_DIR, mode=0o700, exist_ok=True)
    try:
        os.chmod(CONFIG_DIR, 0o700)
        os.chmod(PENDING_DIR, 0o700)
    except OSError:
        pass
