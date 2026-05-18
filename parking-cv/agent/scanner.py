"""
LAN Camera Scanner.
Discovers HTTP camera streams on the local network by scanning common ports.
"""

import socket
import logging
import base64
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict

logger = logging.getLogger(__name__)

# Common camera stream ports
DEFAULT_PORTS = [80, 81, 554, 8080, 8554]

# Known camera stream paths to probe
STREAM_PATHS = [
    "/stream",    # ESP32-CAM
    "/capture",   # ESP32-CAM snapshot
    "/",          # Generic
    "/video",     # Some IP cameras
]


def get_local_subnet() -> str:
    """Auto-detect local /24 subnet."""
    try:
        # Create a socket to determine local IP (doesn't actually connect)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
        # Derive /24 subnet
        parts = local_ip.split(".")
        return f"{parts[0]}.{parts[1]}.{parts[2]}"
    except Exception as e:
        logger.error(f"Failed to detect local subnet: {e}")
        return "192.168.1"


def probe_camera(ip: str, port: int, timeout: float = 1.5) -> Dict | None:
    """
    Probe a single IP:port for camera stream.
    Returns {ip_address, port, stream_url} or None.
    """
    for path in STREAM_PATHS:
        url = f"http://{ip}:{port}{path}"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content_type = resp.headers.get("Content-Type", "")
                # Check if response looks like a video/image stream
                if any(t in content_type.lower() for t in [
                    "multipart", "image", "video", "jpeg", "mjpeg", "octet-stream"
                ]):
                    # For ESP32-CAM, the stream is at /stream but we want to store it
                    stream_url = f"http://{ip}:{port}/stream" if port == 81 else url
                    logger.info(f"Found camera at {url} (Content-Type: {content_type})")
                    return {
                        "ip_address": ip,
                        "port": port,
                        "stream_url": stream_url,
                    }
        except Exception:
            continue
    return None


def grab_snapshot(ip: str, port: int, timeout: float = 2.0) -> str | None:
    """Try to grab a single JPEG frame from the camera. Returns base64 data URL or None."""
    snapshot_paths = ["/capture", "/snapshot", "/jpg", "/image.jpg", "/"]
    for path in snapshot_paths:
        url = f"http://{ip}:{port}{path}"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content_type = resp.headers.get("Content-Type", "")
                if "image" in content_type.lower() or "jpeg" in content_type.lower():
                    data = resp.read(512_000)  # max 500KB
                    b64 = base64.b64encode(data).decode("ascii")
                    return f"data:image/jpeg;base64,{b64}"
        except Exception:
            continue
    return None


def scan_subnet(
    subnet: str = None,
    ports: List[int] = None,
    max_workers: int = 50,
    timeout: float = 1.5,
) -> List[Dict]:
    """
    Scan a /24 subnet for HTTP camera streams.

    Args:
        subnet: Base subnet (e.g., "192.168.1"). Auto-detected if None.
        ports: Ports to scan. Defaults to common camera ports.
        max_workers: ThreadPoolExecutor worker count.
        timeout: Connection timeout per probe.

    Returns:
        List of discovered cameras: [{ip_address, port, stream_url}]
    """
    if subnet is None:
        subnet = get_local_subnet()
    if ports is None:
        ports = DEFAULT_PORTS

    logger.info(f"Scanning {subnet}.1-254 on ports {ports} (timeout={timeout}s)")

    discoveries = []
    tasks = []

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for host in range(1, 255):
            ip = f"{subnet}.{host}"
            for port in ports:
                tasks.append(executor.submit(probe_camera, ip, port, timeout))

        for future in as_completed(tasks):
            result = future.result()
            if result:
                discoveries.append(result)

    # Deduplicate by IP (keep first port found)
    seen_ips = set()
    unique = []
    for d in discoveries:
        key = f"{d['ip_address']}:{d['port']}"
        if key not in seen_ips:
            seen_ips.add(key)
            unique.append(d)

    # Grab preview snapshots (post-scan, non-blocking per camera)
    for cam in unique:
        try:
            snapshot = grab_snapshot(cam["ip_address"], cam["port"], timeout=timeout)
            if snapshot:
                cam["snapshot_base64"] = snapshot
                logger.info(f"Snapshot grabbed for {cam['ip_address']}:{cam['port']}")
        except Exception:
            pass  # snapshot is optional, skip on failure

    logger.info(f"Scan complete: found {len(unique)} cameras")
    return unique
