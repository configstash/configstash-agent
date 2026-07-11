import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from configstash_agent import __version__
from configstash_agent.config import PENDING_DIR, AgentConfig

logger = logging.getLogger(__name__)

_RETRY_DELAYS = [1, 3, 9]  # delays (seconds) before retry 1, 2, 3 → 4 total attempts


class ApiSender:
    def __init__(self, config: AgentConfig) -> None:
        self.api_url = config.api_url
        self._headers = {"X-Agent-Token": config.agent_token}
        Path(PENDING_DIR).mkdir(parents=True, exist_ok=True)

    # ── public API ─────────────────────────────────────────────────────────────

    def send_backup(self, device_id: str, config_text: str, device_name: str) -> dict | None:
        payload = {"device_id": device_id, "config": config_text}
        try:
            return self._post_with_retry(f"{self.api_url}/api/v1/backups", payload, device_name)
        except Exception as e:
            logger.error("[%s] All retries exhausted, saving to pending: %s", device_name, e)
            self._save_pending(device_id, config_text, device_name)
            return None

    def send_heartbeat(self) -> bool:
        try:
            resp = requests.post(
                f"{self.api_url}/api/v1/heartbeat",
                json={"version": __version__},
                headers=self._headers,
                timeout=10,
            )
            resp.raise_for_status()
            return True
        except Exception as e:
            logger.warning("Heartbeat failed: %s", e)
            return False

    def flush_pending(self) -> tuple[int, int]:
        """Returns (flushed, failed) counts."""
        pending = sorted(Path(PENDING_DIR).glob("*.json"))
        if not pending:
            return 0, 0

        logger.info("Flushing %d pending backup(s)...", len(pending))
        flushed = failed = 0
        for path in pending:
            try:
                with open(path) as f:
                    data = json.load(f)
                result = self._post_with_retry(
                    f"{self.api_url}/api/v1/backups",
                    {"device_id": data["device_id"], "config": data["config"]},
                    data.get("device_name", path.stem),
                )
                if result is not None:
                    path.unlink()
                    flushed += 1
                    logger.info("Flushed pending: %s", path.name)
            except Exception as e:
                failed += 1
                logger.warning("Failed to flush %s: %s", path.name, e)
        return flushed, failed

    # ── internals ──────────────────────────────────────────────────────────────

    def _post_with_retry(self, url: str, payload: dict, label: str = "") -> dict:
        last_exc: Exception | None = None
        total = len(_RETRY_DELAYS) + 1  # 4 attempts

        for attempt in range(1, total + 1):
            try:
                resp = requests.post(url, json=payload, headers=self._headers, timeout=30)
                resp.raise_for_status()
                return resp.json()
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code < 500:
                    raise  # 4xx → config error, don't retry
                last_exc = e
            except requests.RequestException as e:
                last_exc = e

            if attempt < total:
                delay = _RETRY_DELAYS[attempt - 1]
                logger.warning("[%s] Attempt %d/%d failed, retrying in %ds...", label, attempt, total, delay)
                time.sleep(delay)

        raise last_exc  # type: ignore[misc]

    def _save_pending(self, device_id: str, config_text: str, device_name: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = Path(PENDING_DIR) / f"{device_id}_{ts}.json"
        # 0600: pending files hold plaintext device configs
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"device_id": device_id, "config": config_text, "device_name": device_name}, f)
        logger.info("Saved pending backup → %s", path)
