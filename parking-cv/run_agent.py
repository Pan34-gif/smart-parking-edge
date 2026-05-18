#!/usr/bin/env python3
"""
Smart Parking System - Edge Agent Mode (v5.0)

New agent-based entry point that supports:
1. Agent registration with backend via token
2. Automatic LAN camera discovery
3. Multi-camera processing (one thread per camera, shared YOLO model)
4. Periodic polling for camera changes (admin activates → detection starts)

Usage:
  python run_agent.py                    # Uses config.json
  python run_agent.py --config my.json   # Custom config

Config format (agent mode):
{
  "backend_url": "https://..../api",
  "agent_token": "32-char-hex-token",
  "model_name": "yolov8n.pt",
  "confidence_threshold": 0.25,
  "scan_ports": [80, 81, 554, 8080],
  "scan_interval_seconds": 300
}
"""

import json
import time
import signal
import logging
import argparse
import sys
import os

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(name)s] %(levelname)s: %(message)s',
    datefmt='%H:%M:%S',
)
logger = logging.getLogger("agent")


def load_config(path: str = "config.json") -> dict:
    with open(path, 'r') as f:
        return json.load(f)


def main():
    parser = argparse.ArgumentParser(description="Smart Parking Edge Agent")
    parser.add_argument("--config", default="config.json", help="Config file path")
    parser.add_argument("--no-scan", action="store_true", help="Skip LAN scanning")
    args = parser.parse_args()

    config = load_config(args.config)

    # Check if this is agent mode or legacy mode
    if 'agent_token' not in config:
        logger.info("No agent_token found — falling back to legacy single-camera mode")
        logger.info("Run: python main.py")
        from main import main as legacy_main
        legacy_main()
        return

    agent_token = config['agent_token']
    backend_url = config['backend_url']

    print("=" * 70)
    print("  Smart Parking System — Edge Agent v5.0")
    print("=" * 70)

    # ─── Step 1: Register with backend ───────────────────────
    from agent.registration import AgentRegistration, AgentHeartbeat

    print("\n[1/5] Registering with backend...")
    reg = AgentRegistration(backend_url, agent_token)
    try:
        agent_info = reg.register()
        print(f"  ✅ Registered! Lot: {agent_info['lot_name']} ({agent_info['lot_id'][:8]}...)")
    except Exception as e:
        print(f"  ❌ Registration failed: {e}")
        print("  Check: is the agent_token correct? Is the backend reachable?")
        sys.exit(1)

    # ─── Step 2: Start agent heartbeat ───────────────────────
    print("[2/5] Starting agent heartbeat...")
    heartbeat = AgentHeartbeat(backend_url, agent_token, interval=10)
    heartbeat.start()
    print("  ✅ Heartbeat running (every 10s)")

    # ─── Step 3: Scan LAN for cameras ────────────────────────
    if not args.no_scan:
        print("[3/5] Scanning local network for cameras...")
        from agent.scanner import scan_subnet
        try:
            scan_ports = config.get('scan_ports', [80, 81, 554, 8080])
            discoveries = scan_subnet(ports=scan_ports, timeout=1.5)
        except Exception as e:
            logger.warning(f"LAN scan failed: {e}")
            print(f"  ⚠ LAN scan failed: {e} (continuing without discovery)")
            discoveries = []

        if discoveries:
            print(f"  ✅ Found {len(discoveries)} camera(s):")
            for d in discoveries:
                print(f"     📷 {d['ip_address']}:{d['port']} → {d['stream_url']}")
            try:
                reg.report_discoveries(discoveries)
                print(f"  ✅ Reported to backend — admin can now activate them")
            except Exception as e:
                logger.warning(f"Failed to report discoveries to backend: {e}")
                print(f"  ⚠ Report failed: {e} (will retry on next rescan)")
        else:
            print("  ⚠ No cameras found on local network")
            print("  Cameras can also be added manually via admin UI")
    else:
        print("[3/5] Skipping LAN scan (--no-scan)")

    # ─── Step 4: Load YOLO model ─────────────────────────────
    print(f"[4/5] Loading YOLOv8 model: {config.get('model_name', 'yolov8n.pt')}")
    from ultralytics import YOLO
    model = YOLO(config.get('model_name', 'yolov8n.pt'))
    print("  ✅ Model loaded")

    # ─── Step 5: Start camera manager ────────────────────────
    print("[5/5] Starting camera manager...")

    # Connect to local MQTT broker (bridges capacity to ESP32 Display)
    from main import connect_mqtt, CapacityPoller, CONFIG as MAIN_CONFIG
    import main as main_module

    # Inject lot_id into main module's CONFIG so CapacityPoller can use it
    MAIN_CONFIG['lot_id'] = agent_info['lot_id']

    print("  [MQTT] Connecting to local broker...")
    main_module.mqtt_client = connect_mqtt()
    main_module.mqtt_client.loop_start()
    print("  ✅ MQTT connected — capacity will bridge to LED display")

    # Start capacity poller (syncs backend → MQTT even for admin-initiated changes)
    cap_poller = CapacityPoller(interval=10)
    cap_poller.start()

    # Import event buffer from main module for reuse
    from main import EventBuffer, EventSender
    event_buffer = EventBuffer()
    sender = EventSender(
        backend_url=backend_url,
        lot_id=agent_info['lot_id'],
        event_buffer=event_buffer,
        timeout=config.get('request_timeout_seconds', 5),
        retry_interval=config.get('retry_interval_seconds', 2),
    )
    sender.start()

    from agent.manager import CameraManager
    manager = CameraManager(
        model=model,
        event_buffer=event_buffer,
        backend_url=backend_url,
        global_config=config,
    )

    # Initial camera load
    cameras = reg.get_cameras()
    if cameras:
        print(f"  ✅ {len(cameras)} activated camera(s) found — starting detection")
        manager.update_cameras(cameras)
    else:
        print("  ⚠ No activated cameras yet — waiting for admin to activate")
        print("  (polling every 30s for changes)")

    print("\n" + "=" * 70)
    print("  Agent is running! Press Ctrl+C to stop.")
    print("=" * 70)

    # Graceful shutdown
    shutdown = False

    def signal_handler(sig, frame):
        nonlocal shutdown
        shutdown = True
        print("\n[SHUTDOWN] Stopping agent...")
        manager.stop_all()
        heartbeat.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)

    # ─── Main loop: poll for camera changes ──────────────────
    poll_interval = 30  # seconds
    scan_interval = config.get('scan_interval_seconds', 300)
    last_scan = time.time()

    while not shutdown:
        time.sleep(poll_interval)

        # Poll for camera changes (admin might activate/deactivate)
        try:
            cameras = reg.get_cameras()
            manager.update_cameras(cameras)

            # Print status
            status = manager.get_status()
            if status:
                fps_info = ", ".join(f"{s['name']}:{s['fps']}fps" for s in status.values())
                logger.info(f"Active cameras: {len(status)} [{fps_info}]")
        except Exception as e:
            logger.warning(f"Camera poll failed: {e}")

        # Periodic rescan
        if not args.no_scan and (time.time() - last_scan) > scan_interval:
            try:
                from agent.scanner import scan_subnet
                discoveries = scan_subnet(
                    ports=config.get('scan_ports', [80, 81, 554, 8080]),
                    timeout=1.5,
                )
            except Exception as e:
                logger.warning(f"Rescan LAN scan failed: {e}")
                discoveries = []

            if discoveries:
                try:
                    reg.report_discoveries(discoveries)
                    logger.info(f"Rescan: found {len(discoveries)} cameras")
                except Exception as e:
                    logger.warning(f"Rescan report failed: {e}")

            last_scan = time.time()


if __name__ == "__main__":
    main()
