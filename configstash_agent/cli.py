import getpass
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import click
import yaml

from configstash_agent import __version__
from configstash_agent.collector import collect_device
from configstash_agent.config import (
    CONFIG_DIR,
    CONFIG_PATH,
    LOG_PATH,
    PENDING_DIR,
    PID_PATH,
    STATUS_PATH,
    AgentConfig,
    ensure_dirs,
    load_config,
)
from configstash_agent.sanitizer import sanitize_config
from configstash_agent.scheduler import run_on_schedule
from configstash_agent.sender import ApiSender

# ── service file paths ────────────────────────────────────────────────────────

_SYSTEMD_UNIT = "/etc/systemd/system/configstash-agent.service"
_LAUNCHD_LABEL = "com.configstash.agent"
_LAUNCHD_PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{_LAUNCHD_LABEL}.plist")

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("configstash_agent")


# ── output helpers ────────────────────────────────────────────────────────────

def _log(msg: str) -> None:
    click.echo(msg)

def _ok(msg: str) -> None:
    click.echo(click.style("✓ ", fg="green") + msg)

def _warn(msg: str) -> None:
    click.echo(click.style("⚠ ", fg="yellow") + msg)

def _err(msg: str) -> None:
    click.echo(click.style("✗ ", fg="red") + msg, err=True)


# ── PID helpers ───────────────────────────────────────────────────────────────

def _pid_write() -> None:
    ensure_dirs()
    Path(PID_PATH).write_text(str(os.getpid()))

def _pid_read() -> int | None:
    if not os.path.exists(PID_PATH):
        return None
    try:
        return int(Path(PID_PATH).read_text().strip())
    except (ValueError, OSError):
        return None

def _pid_clear() -> None:
    try:
        os.remove(PID_PATH)
    except OSError:
        pass

def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


# ── service helpers ───────────────────────────────────────────────────────────

def _service_path() -> str:
    return _LAUNCHD_PLIST if sys.platform == "darwin" else _SYSTEMD_UNIT

def _service_installed() -> bool:
    return os.path.exists(_service_path())

def _agent_bin() -> str:
    found = shutil.which("configstash-agent")
    return found if found else os.path.abspath(sys.argv[0])

def _check_api(api_url: str) -> bool:
    try:
        import requests
        resp = requests.get(f"{api_url.rstrip('/')}/healthz", timeout=5)
        return resp.status_code == 200
    except Exception:
        return False


# ── daemonize ─────────────────────────────────────────────────────────────────

def _daemonize() -> None:
    """Unix double-fork daemonization. Caller must print any user-facing messages first."""
    if sys.platform == "win32":
        _err("--daemonize is not supported on Windows. Use 'install-service' instead.")
        sys.exit(1)

    # First fork — decouple from parent
    if os.fork() > 0:
        sys.exit(0)

    os.setsid()

    # Second fork — prevent reacquiring a terminal
    if os.fork() > 0:
        sys.exit(0)

    # Redirect stdin/stdout/stderr → /dev/null (daemon logs go to LOG_PATH)
    devnull = open(os.devnull, "r")
    devnull_w = open(os.devnull, "w")
    os.dup2(devnull.fileno(), sys.stdin.fileno())
    os.dup2(devnull_w.fileno(), sys.stdout.fileno())
    os.dup2(devnull_w.fileno(), sys.stderr.fileno())


# ── backup runner ─────────────────────────────────────────────────────────────

def _save_status(config: AgentConfig, results: dict) -> None:
    data = {
        "version": __version__,
        "last_run": datetime.now(timezone.utc).isoformat(),
        "device_count": len(config.devices),
        "api_url": config.api_url,
        "last_run_results": results,
    }
    with open(STATUS_PATH, "w") as f:
        json.dump(data, f, indent=2)


def _run_once(config: AgentConfig, *, dry_run: bool = False) -> dict:
    sender = ApiSender(config) if not dry_run else None
    results = {"success": 0, "unchanged": 0, "failed": 0}

    if sender:
        pending_flushed, pending_failed = sender.flush_pending()
        if pending_flushed:
            _log(f"Flushed {pending_flushed} pending backup(s)")
        if pending_failed:
            _warn(f"{pending_failed} pending backup(s) still failed")

        _log("Sending heartbeat...")
        if sender.send_heartbeat():
            _ok("Heartbeat sent")
        else:
            _warn("Heartbeat failed (API may be unreachable)")

    if not config.devices:
        _warn("No devices configured.")
        return results

    _log(f"\nCollecting from {len(config.devices)} device(s)...\n")

    for device in config.devices:
        _log(f"[{device.name}] Connecting to {device.host}:{device.port} ({device.device_type})...")
        result = collect_device(device)

        if not result.success:
            _err(f"[{device.name}] Connection failed: {result.error}")
            results["failed"] += 1
            continue

        _ok(f"[{device.name}] Collected {result.lines} lines")

        if config.sanitize_secrets or config.sanitize_public_ips:
            sanitized = sanitize_config(
                result.config,
                mask_secrets=config.sanitize_secrets,
                mask_public_ips=config.sanitize_public_ips,
            )
            result.config = sanitized.config
            if sanitized.secrets_masked or sanitized.ips_masked:
                _ok(
                    f"[{device.name}] Sanitized: {sanitized.secrets_masked} secret(s), "
                    f"{sanitized.ips_masked} public IP(s) masked"
                )

        if dry_run:
            _log(f"[{device.name}] Dry run — not sending to API")
            results["success"] += 1
            continue

        _log(f"[{device.name}] Sending backup (device_id={device.device_id[:8]}...)...")
        response = sender.send_backup(device.device_id, result.config, device.name)

        if response is None:
            _err(f"[{device.name}] Send failed — saved to pending")
            results["failed"] += 1
        elif response.get("status") == "unchanged":
            _ok(f"[{device.name}] Unchanged — no save needed")
            results["unchanged"] += 1
        else:
            _ok(f"[{device.name}] Saved — backup_id={response.get('backup_id')}")
            results["success"] += 1

    return results


# ── CLI ────────────────────────────────────────────────────────────────────────

@click.group()
@click.option("--config", "-c", default=None, metavar="PATH", help="Config file path")
@click.version_option(__version__, prog_name="configstash-agent")
@click.pass_context
def main(ctx: click.Context, config: str | None) -> None:
    """ConfigStash Agent — collect and ship network device configs."""
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config or CONFIG_PATH


@main.command()
def init() -> None:
    """Create ~/.configstash/config.yaml interactively."""
    ensure_dirs()

    if os.path.exists(CONFIG_PATH):
        if not click.confirm(f"Config already exists at {CONFIG_PATH}. Overwrite?", default=False):
            return

    api_url = click.prompt("API URL", default="http://localhost:8000")
    agent_token = click.prompt("Agent token")

    config_data = {
        "api_url": api_url,
        "agent_token": agent_token,
        "devices": [],
        "schedule": "0 */6 * * *",
    }

    with open(CONFIG_PATH, "w") as f:
        yaml.dump(config_data, f, default_flow_style=False, allow_unicode=True)
    os.chmod(CONFIG_PATH, 0o600)  # contains the agent token and device passwords

    if api_url.startswith("http://") and "localhost" not in api_url and "127.0.0.1" not in api_url:
        _warn("API URL uses plain HTTP — the agent token and device configs will travel unencrypted. Use HTTPS in production.")

    _ok(f"Config created at {CONFIG_PATH}")
    _log("Add devices to the config file, then run: configstash-agent run")


@main.command("run")
@click.pass_context
def run_cmd(ctx: click.Context) -> None:
    """Collect backups from all devices and send to API (one-shot)."""
    config_path = ctx.obj["config_path"]
    if not os.path.exists(config_path):
        _err(f"Config not found: {config_path}. Run 'configstash-agent init' first.")
        sys.exit(1)

    config = load_config(config_path)
    _log(f"ConfigStash Agent v{__version__} — one-shot run")
    _log(f"API: {config.api_url}  |  devices: {len(config.devices)}\n")

    results = _run_once(config)
    _save_status(config, results)

    _log(f"\nDone: {results['success']} saved, {results['unchanged']} unchanged, {results['failed']} failed")


@main.command("start")
@click.option("--daemonize", "-d", is_flag=True, help="Run in background (detach from terminal)")
@click.pass_context
def start_cmd(ctx: click.Context, daemonize: bool) -> None:
    """Start daemon mode — collect on cron schedule with heartbeat every 5 min."""
    config_path = ctx.obj["config_path"]
    if not os.path.exists(config_path):
        _err(f"Config not found: {config_path}. Run 'configstash-agent init' first.")
        sys.exit(1)

    # Prevent double-start
    existing_pid = _pid_read()
    if existing_pid and _is_running(existing_pid):
        _err(f"Agent is already running (PID {existing_pid}). Run 'configstash-agent stop' first.")
        sys.exit(1)

    config = load_config(config_path)

    if daemonize:
        _log(f"ConfigStash Agent v{__version__} starting in background...")
        _log(f"Logs → {LOG_PATH}")
        _log("Run 'configstash-agent status' to check.")
        _daemonize()
        # ── daemon process only ──────────────────────────────────────────────
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            filename=LOG_PATH,
            force=True,
        )
    else:
        _log(f"ConfigStash Agent v{__version__} starting")
        _log(f"API: {config.api_url}  |  devices: {len(config.devices)}  |  schedule: {config.schedule}")
        _log("Press Ctrl+C to stop.\n")
        if not _service_installed():
            click.echo(
                click.style("💡 Tip: ", fg="cyan") +
                "Run 'configstash-agent install-service' to auto-start on boot "
                "(recommended for production)\n"
            )

    _pid_write()

    stop_event = threading.Event()

    def _handle_stop(signum, frame):  # noqa: ARG001
        logger.info("Received signal %d, finishing current cycle then stopping...", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    sender = ApiSender(config)

    def job() -> None:
        logger.info("Starting scheduled backup run")
        if not daemonize:
            _log(f"\n{'─' * 50}")
            _log(f"Scheduled run at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        results = _run_once(config)
        _save_status(config, results)
        logger.info(
            "Run complete: saved=%d unchanged=%d failed=%d",
            results["success"], results["unchanged"], results["failed"],
        )
        if not daemonize:
            _log(
                f"Done: {results['success']} saved, "
                f"{results['unchanged']} unchanged, {results['failed']} failed"
            )

    try:
        run_on_schedule(config.schedule, job, heartbeat_fn=sender.send_heartbeat, stop_event=stop_event)
    finally:
        _pid_clear()
        logger.info("Agent stopped gracefully")
        if not daemonize:
            _log("\nAgent stopped gracefully")


@main.command("stop")
def stop_cmd() -> None:
    """Stop the running agent daemon."""
    pid = _pid_read()
    if not pid or not _is_running(pid):
        _pid_clear()
        _warn("Agent is not running")
        return

    _log(f"Stopping agent (PID {pid})...")
    os.kill(pid, signal.SIGTERM)

    for _ in range(100):  # wait up to 10 seconds (100 × 100ms)
        time.sleep(0.1)
        if not _is_running(pid):
            break
    else:
        _warn("Agent did not stop within 10s — sending SIGKILL")
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    _pid_clear()
    _ok("Agent stopped")


@main.command("test")
@click.pass_context
def test_cmd(ctx: click.Context) -> None:
    """Test SSH connections to all devices without sending to API (dry run)."""
    config_path = ctx.obj["config_path"]
    if not os.path.exists(config_path):
        _err(f"Config not found: {config_path}. Run 'configstash-agent init' first.")
        sys.exit(1)

    config = load_config(config_path)
    _log(f"ConfigStash Agent v{__version__} — dry run ({len(config.devices)} device(s))\n")

    _run_once(config, dry_run=True)


@main.command("demo")
@click.option("--api-url", required=True, help="API URL, e.g. http://localhost:8000")
@click.option("--token", required=True, help="Agent token (cst_agent_...)")
@click.option("--repeat", default=1, show_default=True, metavar="N",
              help="Send N backups in a row (each with slightly different config)")
def demo_cmd(api_url: str, token: str, repeat: int) -> None:
    """Send fake MikroTik config backup(s) to the API — no SSH needed."""
    import requests
    from configstash_agent.demo import DEMO_DEVICE_NAME, run_demo

    _log(f"ConfigStash Agent v{__version__} — demo mode")
    _log(f"API: {api_url}\n")

    for i in range(repeat):
        if repeat > 1:
            _log(f"[{i + 1}/{repeat}] Generating backup...")

        try:
            device_id, config = run_demo(api_url, token)
        except requests.HTTPError as e:
            _err(f"API error: {e.response.status_code} {e.response.text}")
            raise SystemExit(1)
        except Exception as e:
            _err(f"Failed: {e}")
            raise SystemExit(1)

        _ok(f"Device: {DEMO_DEVICE_NAME} (id={device_id[:8]}...)")
        _log(f"Config: {len(config.splitlines())} lines generated")

        try:
            resp = requests.post(
                f"{api_url.rstrip('/')}/api/v1/backups",
                json={"device_id": device_id, "config": config},
                headers={"X-Agent-Token": token},
                timeout=30,
            )
            resp.raise_for_status()
            result = resp.json()
        except requests.HTTPError as e:
            _err(f"Backup send failed: {e.response.status_code} {e.response.text}")
            raise SystemExit(1)
        except Exception as e:
            _err(f"Backup send failed: {e}")
            raise SystemExit(1)

        if result.get("status") == "unchanged":
            _ok("Status: unchanged (identical to previous backup)")
        else:
            bid = result.get("backup_id", "")
            has_changes = result.get("has_changes", True)
            _ok(f"Status: saved  backup_id={bid}  has_changes={has_changes}")

    _log("\nDone. Open the web UI to see the backup and diff.")


@main.command("install-service")
@click.pass_context
def install_service_cmd(ctx: click.Context) -> None:
    """Install agent as a system service (auto-start on boot)."""
    config_path = ctx.obj["config_path"]
    if not os.path.exists(config_path):
        _err(f"Config not found: {config_path}. Run 'configstash-agent init' first.")
        sys.exit(1)

    if _service_installed():
        _warn(f"Service already installed at {_service_path()}")
        if not click.confirm("Reinstall?", default=False):
            return

    bin_path = _agent_bin()

    if sys.platform == "darwin":
        _install_launchd(bin_path, config_path)
    elif sys.platform.startswith("linux"):
        _install_systemd(bin_path, config_path)
    else:
        _err(f"Unsupported platform: {sys.platform}. Install the service manually.")
        sys.exit(1)

    _ok("Agent installed as system service (auto-start on boot)")

    if click.confirm("\nStart agent now? [Y/n]", default=True):
        _service_start()
        _ok("Agent started")


@main.command("uninstall-service")
def uninstall_service_cmd() -> None:
    """Remove agent system service and stop auto-start on boot."""
    if not _service_installed():
        _warn("Service is not installed")
        return

    # Graceful stop first
    pid = _pid_read()
    if pid and _is_running(pid):
        _log(f"Stopping agent (PID {pid})...")
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            time.sleep(0.1)
            if not _is_running(pid):
                break
        _pid_clear()

    if sys.platform == "darwin":
        _uninstall_launchd()
    else:
        _uninstall_systemd()

    _ok("Agent service removed. Agent will no longer start on boot.")


@main.command("status")
@click.pass_context
def status_cmd(ctx: click.Context) -> None:
    """Show agent status, service info, and API connectivity."""
    config_path = ctx.obj["config_path"]

    # ── Process ──────────────────────────────────────────────────────────────
    pid = _pid_read()
    if pid and _is_running(pid):
        proc_line = click.style(f"Running (PID {pid})", fg="green")
    else:
        _pid_clear()
        proc_line = click.style("Stopped", fg="red")

    # ── Service ──────────────────────────────────────────────────────────────
    if _service_installed():
        kind = "launchd" if sys.platform == "darwin" else "systemd"
        svc_line = click.style(f"Installed ({kind})", fg="green")
        boot_line = click.style("Yes", fg="green")
    else:
        svc_line = click.style("Not installed", fg="yellow")
        boot_line = click.style("No", fg="yellow")

    _log(f"Process:       {proc_line}")
    _log(f"Service:       {svc_line}")
    _log(f"Auto-start:    {boot_line}")

    # ── Backup stats ─────────────────────────────────────────────────────────
    if os.path.exists(STATUS_PATH):
        with open(STATUS_PATH) as f:
            data = json.load(f)
        last_run = data.get("last_run", "never")
        results = data.get("last_run_results", {})
        device_count = data.get("device_count", 0)
        pending = len(list(Path(PENDING_DIR).glob("*.json"))) if os.path.exists(PENDING_DIR) else 0
        _log(f"Last backup:   {last_run}")
        _log(
            f"Last results:  saved={results.get('success', 0)}  "
            f"unchanged={results.get('unchanged', 0)}  "
            f"failed={results.get('failed', 0)}"
        )
        _log(f"Devices:       {device_count}")
        _log(f"Pending:       {pending} backup(s) waiting to be sent")
    else:
        _log("Last backup:   Never")
        _log("Devices:       Unknown")

    # ── API connectivity ──────────────────────────────────────────────────────
    api_url = None
    if os.path.exists(STATUS_PATH):
        with open(STATUS_PATH) as f:
            api_url = json.load(f).get("api_url")
    if not api_url and os.path.exists(config_path):
        try:
            api_url = load_config(config_path).api_url
        except Exception:
            pass

    if api_url:
        ok = _check_api(api_url)
        api_line = click.style("OK", fg="green") if ok else click.style("Failed", fg="red")
        _log(f"API:           {api_url}  [{api_line}]")
    else:
        _log("API:           Unknown (no config)")

    _log(f"Version:       {__version__}")


@main.command("uninstall")
@click.pass_context
def uninstall_cmd(ctx: click.Context) -> None:
    """Fully remove the agent from this machine (keeps cloud backups intact)."""
    config_path = ctx.obj["config_path"]

    # Grab api_url before we delete anything
    api_url = None
    if os.path.exists(STATUS_PATH):
        try:
            with open(STATUS_PATH) as f:
                api_url = json.load(f).get("api_url")
        except Exception:
            pass
    if not api_url and os.path.exists(config_path):
        try:
            api_url = load_config(config_path).api_url
        except Exception:
            pass

    # Confirmation
    click.echo()
    click.echo(click.style("This will remove ConfigStash agent, all local configs", fg="yellow"))
    click.echo(click.style("and pending backups from this machine.", fg="yellow"))
    click.echo(click.style("Your backups in the cloud will NOT be deleted.", fg="green"))
    click.echo()
    if not click.confirm("Continue? [y/N]", default=False):
        _log("Aborted.")
        return

    # 1. Stop agent if running
    pid = _pid_read()
    if pid and _is_running(pid):
        _log(f"Stopping agent (PID {pid})...")
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            time.sleep(0.1)
            if not _is_running(pid):
                break
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        _ok("Agent stopped")

    # 2. Remove system service if installed
    if _service_installed():
        _log("Removing system service...")
        if sys.platform == "darwin":
            _uninstall_launchd()
        else:
            _uninstall_systemd()

    # 3. Delete ~/.configstash/
    if os.path.exists(CONFIG_DIR):
        shutil.rmtree(CONFIG_DIR, ignore_errors=True)
        _ok(f"Removed {CONFIG_DIR}")

    # 4. Uninstall the package (last — removes the binary itself)
    _log("Uninstalling package...")
    result = subprocess.run(
        [sys.executable, "-m", "pip", "uninstall", "configstash-agent", "-y"],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        _ok("Package uninstalled")
    else:
        _warn(f"pip uninstall failed (may already be removed): {result.stderr.strip()}")

    # 5. Done
    click.echo()
    click.echo(click.style("✓ ConfigStash agent removed.", fg="green"))
    if api_url:
        click.echo(f"  Cloud backups are still available at {api_url}")
    click.echo("  To delete cloud data, use your account settings at configstash.io")


# ── service install helpers ───────────────────────────────────────────────────

def _install_systemd(bin_path: str, config_path: str) -> None:
    unit = f"""[Unit]
Description=ConfigStash Agent
Documentation=https://github.com/configstash/configstash
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={getpass.getuser()}
ExecStart={bin_path} --config {config_path} start
Restart=on-failure
RestartSec=30
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""
    try:
        Path(_SYSTEMD_UNIT).write_text(unit)
    except PermissionError:
        _err(f"Permission denied: cannot write {_SYSTEMD_UNIT}")
        _err("Try: sudo configstash-agent install-service")
        sys.exit(1)

    os.system("systemctl daemon-reload")
    os.system("systemctl enable configstash-agent")
    _ok(f"Systemd unit → {_SYSTEMD_UNIT}")


def _install_launchd(bin_path: str, config_path: str) -> None:
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{_LAUNCHD_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{bin_path}</string>
    <string>--config</string>
    <string>{config_path}</string>
    <string>start</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>{LOG_PATH}</string>
  <key>StandardErrorPath</key>
  <string>{LOG_PATH}</string>
  <key>ProcessType</key>
  <string>Background</string>
</dict>
</plist>
"""
    os.makedirs(os.path.dirname(_LAUNCHD_PLIST), exist_ok=True)
    Path(_LAUNCHD_PLIST).write_text(plist)
    _ok(f"LaunchAgent plist → {_LAUNCHD_PLIST}")


def _service_start() -> None:
    if sys.platform == "darwin":
        os.system(f"launchctl load -w '{_LAUNCHD_PLIST}'")
    else:
        os.system("systemctl start configstash-agent")


def _uninstall_launchd() -> None:
    os.system(f"launchctl unload -w '{_LAUNCHD_PLIST}' 2>/dev/null")
    try:
        os.remove(_LAUNCHD_PLIST)
    except OSError:
        pass
    _ok(f"LaunchAgent removed: {_LAUNCHD_PLIST}")


def _uninstall_systemd() -> None:
    os.system("systemctl disable --now configstash-agent 2>/dev/null")
    try:
        os.remove(_SYSTEMD_UNIT)
    except OSError:
        pass
    os.system("systemctl daemon-reload")
    _ok(f"Systemd unit removed: {_SYSTEMD_UNIT}")
