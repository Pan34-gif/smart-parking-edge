"""
Agent Registration & Communication with Backend API.
Handles: register, heartbeat, get_cameras, report_discoveries.
"""

import socket
import threading
import time
import logging
import requests

logger = logging.getLogger(__name__)


class AgentRegistration:
    """Manages agent lifecycle with the cloud backend."""

    def __init__(self, backend_url: str, agent_token: str, timeout: int = 10):
        self.backend_url = backend_url.rstrip('/')
        self.headers = {
            "Authorization": f"Bearer {agent_token}",
            "Content-Type": "application/json",
        }
        self.timeout = timeout
        self.agent_info = None  # Populated after register()

    def register(self) -> dict:
        """
        Register agent with backend. Returns {agent_id, lot_id, lot_name, lot_max_capacity}.
        """
        try:
            hostname = socket.gethostname()
            local_ip = socket.gethostbyname(hostname)
        except Exception:
            hostname = "unknown"
            local_ip = "unknown"

        resp = requests.post(
            f"{self.backend_url}/agent/register",
            headers=self.headers,
            json={"hostname": hostname, "ip": local_ip, "version": "5.0"},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        self.agent_info = resp.json()
        logger.info(f"Registered as agent {self.agent_info['agent_id']} for lot '{self.agent_info['lot_name']}'")
        return self.agent_info

    def get_cameras(self) -> list:
        """
        Fetch activated cameras + their configs from backend.
        Returns [{camera_id, name, stream_url, lot_id, zones, entry_line, exit_line}]
        """
        resp = requests.get(
            f"{self.backend_url}/agent/cameras",
            headers=self.headers,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        cameras = resp.json()
        logger.info(f"Fetched {len(cameras)} activated cameras")
        return cameras

    def report_discoveries(self, cameras: list) -> dict:
        """
        Report discovered cameras from LAN scan to backend.
        cameras: [{ip_address, port, stream_url}]
        """
        resp = requests.post(
            f"{self.backend_url}/agent/discover",
            headers=self.headers,
            json={"cameras": cameras},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        result = resp.json()
        logger.info(f"Reported {result.get('count', 0)} discoveries to backend")
        return result


class AgentHeartbeat(threading.Thread):
    """Background thread that sends agent-level heartbeat every interval seconds."""

    def __init__(self, backend_url: str, agent_token: str, interval: int = 10):
        super().__init__(daemon=True)
        self.backend_url = backend_url.rstrip('/')
        self.headers = {
            "Authorization": f"Bearer {agent_token}",
            "Content-Type": "application/json",
        }
        self.interval = interval
        self.running = True

    def run(self):
        while self.running:
            try:
                requests.post(
                    f"{self.backend_url}/agent/heartbeat",
                    headers=self.headers,
                    timeout=5,
                )
            except Exception as e:
                logger.warning(f"Agent heartbeat failed: {e}")
            time.sleep(self.interval)

    def stop(self):
        self.running = False
