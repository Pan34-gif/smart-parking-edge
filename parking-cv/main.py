#!/usr/bin/env python3
"""
Smart Parking System - Edge AI Script (v4.0)
Detects vehicles crossing directional ENTRY and EXIT lines using vector/dot product analysis.

NEW IN V4.0:
1. Directional line crossing detection with multiple zones
2. Vector/dot product math to determine crossing direction
3. Support for multiple entry/exit zones per camera
4. Normal vector visualization with directional arrows
5. Cleaner architecture with simplified zone management

FAULT TOLERANCE FEATURES:
1. UUID generation for idempotency
2. In-memory event buffer with retry logic
3. Background thread for HTTP requests
4. Buffer persistence on crash (atexit)
5. Graceful degradation on network failure
"""

import cv2
import json
import uuid
import time
import threading
import atexit
import requests
import numpy as np
import base64
from datetime import datetime
from typing import Dict, List, Tuple, Optional, Set
from ultralytics import YOLO
import logging
import paho.mqtt.client as mqtt
import os

logger = logging.getLogger(__name__)

# =============================================================================
# CONFIGURATION
# =============================================================================

def load_config(config_path: str = "config.json") -> dict:
    """Load configuration from JSON file."""
    with open(config_path, 'r') as f:
        return json.load(f)

CONFIG = load_config()

# =============================================================================
# DYNAMIC CONFIGURATION (Updated via MQTT hot-reload)
# =============================================================================
# Thread-safe configuration that can be updated without restarting
# Zones array: [{"id": "line-001", "type": "entry", "p1": {"x": 0.0, "y": 0.5}, "p2": {"x": 1.0, "y": 0.5}, "flipDirection": false}]
detection_config = {
    'zones': CONFIG.get('zones', [
        {
            'id': 'entry-default',
            'type': 'entry',
            'p1': {'x': 0.0, 'y': 0.3},
            'p2': {'x': 1.0, 'y': 0.3},
            'flipDirection': False
        },
        {
            'id': 'exit-default',
            'type': 'exit',
            'p1': {'x': 0.0, 'y': 0.5},
            'p2': {'x': 1.0, 'y': 0.5},
            'flipDirection': False
        }
    ])
}
config_lock = threading.Lock()

# =============================================================================
# MQTT CLIENT FOR CONFIG HOT-RELOAD
# =============================================================================
mqtt_client: Optional[mqtt.Client] = None

def on_config_update(client: mqtt.Client, userdata, msg: mqtt.MQTTMessage) -> None:
    """
    MQTT callback: Receive config updates from admin dashboard
    Hot-reloads detection zones without restarting the loop!

    V4.0: Now handles zones array format with directional lines.
    """
    try:
        config_update = json.loads(msg.payload.decode())
        new_zones = config_update.get('zones')

        if new_zones is not None and isinstance(new_zones, list):
            with config_lock:
                old_zones = detection_config['zones']
                detection_config['zones'] = new_zones
                logger.info(f"✅ MQTT: Zones updated: {len(old_zones)} → {len(new_zones)} zones")
                for zone in new_zones:
                    logger.info(f"   - Zone {zone['id']}: type={zone['type']}, flip={zone['flipDirection']}")
    except Exception as e:
        logger.error(f"❌ MQTT: Failed to update config: {e}")

def connect_mqtt() -> mqtt.Client:
    """Connect to local MQTT broker for config hot-reload and capacity bridge"""
    global mqtt_client

    broker_host = CONFIG.get('mqtt_broker', 'localhost')
    broker_port = CONFIG.get('mqtt_port', 1883)
    username = CONFIG.get('mqtt_username', '')
    password = CONFIG.get('mqtt_password', '')

    client_id = f"parking-cv-{CONFIG.get('camera_id', 'unknown')}"

    # Initialize client for paho-mqtt v2.x with CallbackAPIVersion.VERSION1
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id)

    if username and password:
        client.username_pw_set(username, password)

    # Assign callbacks using = operator (not calling them as methods)
    client.on_connect = lambda client, userdata, flags, rc: \
        logger.info(f"✅ MQTT: Connected to local broker ({broker_host}:{broker_port})")

    client.on_message = on_config_update

    try:
        client.connect(broker_host, broker_port)

        # Subscribe to config update topic for this camera
        config_topic = f"{CONFIG.get('mqtt_topic_config', 'parking/config/')}{CONFIG.get('camera_id')}/update"
        client.subscribe(config_topic, qos=1)
        logger.info(f"📡 MQTT: Subscribed to {config_topic}")

    except Exception as e:
        logger.error(f"❌ MQTT: Failed to connect: {e}")

    return client

# =============================================================================
# SNAPSHOT UPLOAD
# =============================================================================

def upload_snapshot(frame: np.ndarray) -> bool:
    """
    Upload camera snapshot to backend on startup.
    This provides the admin UI with the actual camera view for zone drawing.
    """
    try:
        # Encode frame as JPEG
        _, buffer = cv2.imencode('.jpg', frame)
        image_base64 = base64.b64encode(buffer).decode('utf-8')

        # Prepare payload
        payload = {
            'image_base64': f'data:image/jpeg;base64,{image_base64}'
        }

        # Send to backend
        camera_id = CONFIG.get('camera_id')
        backend_url = CONFIG.get('backend_url')
        snapshot_url = f"{backend_url}/cameras/{camera_id}/snapshot"

        response = requests.post(snapshot_url, json=payload, timeout=10)

        if response.status_code == 200:
            logger.info(f"✅ SNAPSHOT: Uploaded successfully to backend")
            return True
        else:
            logger.warning(f"⚠ SNAPSHOT: Upload failed with status {response.status_code}")
            return False

    except Exception as e:
        logger.error(f"❌ SNAPSHOT: Upload failed: {e}")
        return False
# =============================================================================
# API UTILITIES
# =============================================================================
def fetch_latest_config() -> bool:
    """Fetch the latest camera configuration (zones) from the backend."""
    try:
        camera_id = CONFIG.get('camera_id')
        backend_url = CONFIG.get('backend_url')
        config_url = f"{backend_url}/cameras/{camera_id}/config"
        
        print(f"[API] Fetching latest zones from backend: {config_url}")
        response = requests.get(config_url, timeout=10)
        
        if response.status_code == 200:
            config_data = response.json()
            new_zones = config_data.get('zones')
            
            if new_zones and isinstance(new_zones, list):
                with config_lock:
                    detection_config['zones'] = new_zones
                print(f"✅ [API] Fetched latest zones from backend ({len(new_zones)} zones)")
                return True
        else:
            print(f"⚠ [API] Failed to fetch config (Status {response.status_code}), using local fallback")
            return False
            
    except Exception as e:
        print(f"❌ [API] Error fetching remote config: {e}")
        return False
        
# =============================================================================
# CONFIG POLLER (Hot-reload via API polling)
# =============================================================================

class ConfigPoller:
    """
    Background thread that periodically fetches latest config from backend API.
    This replaces MQTT hot-reload when the broker is unreachable from cloud.
    """

    def __init__(self, interval: int = 60):
        self.interval = interval
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        print(f"[CONFIG] Config poller started (every {self.interval}s)")

    def _run(self):
        while True:
            time.sleep(self.interval)
            try:
                changed = fetch_latest_config()
                if changed:
                    print(f"[CONFIG] Zones updated via API polling")
            except Exception as e:
                logger.warning(f"Config poll failed: {e}")

class CapacityPoller:
    """
    Background thread that polls lot capacity from backend and bridges to local MQTT.
    This ensures the LED display stays in sync even when capacity changes come from
    admin actions (reconcile, delete event) that don't go through parking-cv.
    """

    def __init__(self, interval: int = 10):
        self.interval = interval
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._last_capacity = None

    def start(self):
        self._thread.start()
        print(f"[CAPACITY] Capacity poller started (every {self.interval}s)")

    def _run(self):
        backend_url = CONFIG.get('backend_url', '')
        lot_id = CONFIG.get('lot_id', '')
        while True:
            time.sleep(self.interval)
            try:
                url = f"{backend_url}/parking/lots/{lot_id}/status"
                resp = requests.get(url, timeout=10)
                if resp.status_code == 200:
                    data = resp.json()
                    current = data.get('current', 0)
                    max_cap = data.get('max', CONFIG.get('lot_max_capacity', 50))

                    # Only publish if capacity changed
                    if self._last_capacity != current:
                        self._last_capacity = current
                        if mqtt_client and mqtt_client.is_connected():
                            cap_topic = CONFIG.get('mqtt_topic_capacity', 'parking/capacity')
                            cap_msg = json.dumps({
                                "current": current,
                                "max": max_cap,
                                "lot_id": lot_id,
                                "timestamp": datetime.now().isoformat()
                            })
                            mqtt_client.publish(cap_topic, cap_msg, qos=1, retain=True)
                            print(f"[CAPACITY] 📡 Synced capacity {current}/{max_cap} → local MQTT")
            except Exception as e:
                logger.debug(f"Capacity poll failed: {e}")

# =============================================================================
# HEARTBEAT SENDER
# =============================================================================

class HeartbeatSender:
    """
    Background thread that sends a periodic heartbeat to the backend.
    Indicates that the AI edge system is alive and processing.
    """

    def __init__(self, backend_url: str, camera_id: str, interval: int = 10):
        self.backend_url = backend_url
        self.camera_id = camera_id
        self.interval = interval
        self.running = False
        self.thread = None

    def start(self) -> None:
        """Start the background heartbeat thread."""
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        logger.info(f"💓 HEARTBEAT: Started (interval={self.interval}s)")

    def stop(self) -> None:
        """Stop the background heartbeat thread."""
        self.running = False
        if self.thread:
            self.thread.join(timeout=2)
        logger.info("💓 HEARTBEAT: Stopped")

    def _run(self) -> None:
        """Main loop: Send heartbeat at fixed intervals."""
        while self.running:
            try:
                # Construct heartbeat URL
                heartbeat_url = f"{self.backend_url}/cameras/{self.camera_id}/heartbeat"
                
                # Send empty POST request
                response = requests.post(heartbeat_url, timeout=5)
                
                if response.status_code == 200:
                    logger.debug(f"💓 HEARTBEAT: Check-in successful for camera {self.camera_id}")
                else:
                    logger.warning(f"💓 HEARTBEAT: Failed with status {response.status_code}")
            
            except Exception as e:
                logger.error(f"💓 HEARTBEAT: Network error: {e}")
            
            # Wait for next interval
            time.sleep(self.interval)

# =============================================================================
# EVENT BUFFER MANAGEMENT
# =============================================================================

class EventBuffer:
    """
    FAULT TOLERANCE: In-memory buffer for parking events.

    If HTTP requests fail (network timeout, server down), events are kept
    in memory and retried in the background. On script crash/shutdown,
    the buffer is saved to disk for recovery.
    """

    def __init__(self, buffer_file: str = "event_buffer.json"):
        self.buffer_file = buffer_file
        self.lock = threading.Lock()
        self.buffer: List[dict] = []
        self._load_from_disk()

    def add_event(self, event: dict) -> None:
        """Add event to buffer."""
        with self.lock:
            self.buffer.append(event)
            print(f"[BUFFER] Added event {event['event_id']} (buffer size: {len(self.buffer)})")

    def get_next_event(self) -> Optional[dict]:
        """Get next event from buffer without removing it."""
        with self.lock:
            if len(self.buffer) == 0:
                return None
            return self.buffer[0]

    def remove_event(self, event_id: str) -> None:
        """Remove event from buffer after successful send."""
        with self.lock:
            self.buffer = [e for e in self.buffer if e['event_id'] != event_id]
            print(f"[BUFFER] Removed event {event_id} (buffer size: {len(self.buffer)})")

    def save_to_disk(self) -> None:
        """
        FAULT TOLERANCE: Save buffer to disk on script shutdown/crash.
        Called automatically by atexit.
        """
        with self.lock:
            try:
                with open(self.buffer_file, 'w') as f:
                    json.dump(self.buffer, f, indent=2)
                print(f"[BUFFER] Saved {len(self.buffer)} events to disk")
            except Exception as e:
                print(f"[BUFFER] Error saving to disk: {e}")

    def pending_count(self) -> int:
        """Return number of events waiting to be sent."""
        with self.lock:
            return len(self.buffer)

    def _load_from_disk(self) -> None:
        """Load events from disk on startup (recovery from crash)."""
        try:
            with open(self.buffer_file, 'r') as f:
                self.buffer = json.load(f)
            print(f"[BUFFER] Loaded {len(self.buffer)} events from disk (recovery mode)")
        except FileNotFoundError:
            print(f"[BUFFER] No backup file found (clean start)")
        except Exception as e:
            print(f"[BUFFER] Error loading from disk: {e}")

# =============================================================================
# HTTP CLIENT WITH RETRY LOGIC
# =============================================================================

class EventSender:
    """
    FAULT TOLERANCE: Background thread that sends events to the backend.

    Continuously processes the event buffer and retries failed requests.
    Implements exponential backoff and proper error handling.
    """

    def __init__(self, backend_url: str, lot_id: str, event_buffer: EventBuffer,
                 timeout: int = 5, retry_interval: int = 2):
        self.backend_url = backend_url
        self.lot_id = lot_id
        self.event_buffer = event_buffer
        self.timeout = timeout
        self.retry_interval = retry_interval
        self.running = False
        self.thread = None

    def start(self) -> None:
        """Start the background sender thread."""
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        print("[SENDER] Background sender thread started")

    def stop(self) -> None:
        """Stop the background sender thread."""
        self.running = False
        if self.thread:
            self.thread.join(timeout=5)
        print("[SENDER] Background sender thread stopped")

    def _run(self) -> None:
        """
        Main loop: Continuously process events from the buffer.

        FAULT TOLERANCE: If request fails, event stays in buffer for retry.
        If request succeeds (200) or duplicate detected (409), remove from buffer.
        """
        while self.running:
            try:
                event = self.event_buffer.get_next_event()

                if event is None:
                    # No events to process, wait
                    time.sleep(self.retry_interval)
                    continue

                # Attempt to send event to backend
                success = self._send_event(event)

                if success:
                    # Remove from buffer after successful send
                    self.event_buffer.remove_event(event['event_id'])
                else:
                    # Event stays in buffer for retry
                    print(f"[SENDER] Keeping event {event['event_id']} in buffer for retry")
                    time.sleep(self.retry_interval)

            except Exception as e:
                print(f"[SENDER] Error in sender thread: {e}")
                time.sleep(self.retry_interval)

    def _send_event(self, event: dict) -> bool:
        """
        Send a single event to the backend.

        Returns:
            bool: True if event was successfully sent or is a duplicate,
                  False if request failed and should be retried.
        """
        try:
            # Construct the v4.0 endpoint URL for lot-specific events
            endpoint_url = f"{self.backend_url}/parking/lots/{self.lot_id}/event"
            response = requests.post(
                endpoint_url,
                json=event,
                timeout=self.timeout
            )

            # Success - event processed
            if response.status_code == 200:
                print(f"[SENDER] ✓ Event {event['event_id']} sent successfully")

                # BRIDGE: Relay capacity update to local MQTT for ESP32 Display
                try:
                    data = response.json()
                    if data.get('capacity') is not None and mqtt_client and mqtt_client.is_connected():
                        cap_topic = CONFIG.get('mqtt_topic_capacity', 'parking/capacity')
                        cap_msg = json.dumps({
                            "current": data['capacity'],
                            "max": data.get('max', CONFIG.get('lot_max_capacity', 100)),
                            "lot_id": self.lot_id,
                            "timestamp": datetime.now().isoformat()
                        })
                        mqtt_client.publish(cap_topic, cap_msg, qos=1, retain=True)
                        print(f"[BRIDGE] 📡 Capacity {data['capacity']} → local MQTT ({cap_topic})")
                except Exception as bridge_err:
                    print(f"[BRIDGE] ⚠ Failed to relay to MQTT: {bridge_err}")

                return True

            # Duplicate - already processed, safe to remove
            elif response.status_code == 409:
                print(f"[SENDER] ⚠ Event {event['event_id']} is duplicate (already processed)")
                return True

            # Server error - retry later
            elif 500 <= response.status_code < 600:
                print(f"[SENDER] ✗ Server error {response.status_code}, will retry")
                return False

            # Other error - log and retry
            else:
                print(f"[SENDER] ✗ Unexpected status {response.status_code}: {response.text}")
                return False

        except requests.exceptions.Timeout:
            print(f"[SENDER] ✗ Request timeout (>{self.timeout}s), will retry")
            return False

        except requests.exceptions.RequestException as e:
            print(f"[SENDER] ✗ Network error: {e}, will retry")
            return False

        except Exception as e:
            print(f"[SENDER] ✗ Unexpected error: {e}, will retry")
            return False

# =============================================================================
# VECTOR MATH UTILITIES
# =============================================================================

def line_intersection(p1: Tuple[int, int], p2: Tuple[int, int],
                     p3: Tuple[int, int], p4: Tuple[int, int]) -> bool:
    """
    Check if line segment p1-p2 intersects with line segment p3-p4.

    Uses the cross-product / CCW method for robust 2D intersection detection.

    Args:
        p1, p2: Endpoints of first line segment (vehicle trajectory)
        p3, p4: Endpoints of second line segment (detection zone line)

    Returns:
        True if segments intersect, False otherwise
    """
    def ccw(A, B, C):
        return (B[0] - A[0]) * (C[1] - A[1]) - (B[1] - A[1]) * (C[0] - A[0])

    ccw1 = ccw(p3, p4, p1)
    ccw2 = ccw(p3, p4, p2)
    ccw3 = ccw(p1, p2, p3)
    ccw4 = ccw(p1, p2, p4)

    return (ccw1 * ccw2 < 0) and (ccw3 * ccw4 < 0)

def get_normal_vector(p1: Tuple[int, int], p2: Tuple[int, int], flip_direction: bool) -> np.ndarray:
    """
    Calculate the normal vector (perpendicular) to a line segment.

    The normal points 90° perpendicular to the line direction.
    If flip_direction is True, the normal is reversed.

    Args:
        p1, p2: Line segment endpoints
        flip_direction: Whether to reverse the normal direction

    Returns:
        Normalized normal vector as numpy array
    """
    # Line vector
    line_vec = np.array([p2[0] - p1[0], p2[1] - p1[1]])

    # Perpendicular vector (rotate 90°)
    normal = np.array([-line_vec[1], line_vec[0]])

    # Flip if needed
    if flip_direction:
        normal = -normal

    # Normalize
    norm = np.linalg.norm(normal)
    if norm > 0:
        normal = normal / norm

    return normal

def dot_product(v1: np.ndarray, v2: np.ndarray) -> float:
    """Calculate dot product of two vectors."""
    return np.dot(v1, v2)

def capture_vehicle_image(frame: np.ndarray, bbox: tuple, padding: int = 20) -> str:
    """
    Capture and encode vehicle image to base64.

    Crops the vehicle bounding box from the frame with padding,
    then encodes to base64 JPEG format for HTTP transmission.

    Args:
        frame: Full video frame
        bbox: Vehicle bounding box (x1, y1, x2, y2) in pixel coordinates
        padding: Pixel padding around the bbox (default: 20)

    Returns:
        Base64 encoded image string with data URL prefix
    """
    x1, y1, x2, y2 = map(int, bbox)
    frame_height, frame_width = frame.shape[:2]

    # Add padding with boundary checks
    x1_padded = max(0, x1 - padding)
    y1_padded = max(0, y1 - padding)
    x2_padded = min(frame_width, x2 + padding)
    y2_padded = min(frame_height, y2 + padding)

    # Crop vehicle image
    vehicle_crop = frame[y1_padded:y2_padded, x1_padded:x2_padded]

    # Resize to max 200px wide to reduce payload for mobile hotspot upload
    max_width = 200
    h, w = vehicle_crop.shape[:2]
    if w > max_width:
        scale = max_width / w
        vehicle_crop = cv2.resize(vehicle_crop, (max_width, int(h * scale)))

    # Encode to JPEG (low quality for fast upload)
    success, encoded = cv2.imencode('.jpg', vehicle_crop, [int(cv2.IMWRITE_JPEG_QUALITY), 50])

    if not success:
        logger.error("Failed to encode vehicle image")
        return ""

    # Convert to base64 with data URL prefix
    base64_string = base64.b64encode(encoded).decode('utf-8')
    return f"data:image/jpeg;base64,{base64_string}"

# =============================================================================
# DIRECTIONAL LINE CROSSING DETECTION
# =============================================================================

class LineCrossingDetector:
    """
    Detects objects crossing directional ENTRY and EXIT lines using vector/dot product analysis.

    V4.0 UPDATE: Directional line crossing with multiple zones!
    - Supports multiple entry/exit zones per camera
    - Uses dot product to determine crossing direction
    - Visualizes normal vectors with directional arrows
    - Preserves YOLO tracking and anti-double-counting from v3.3
    """

    # COCO class IDs for vehicles
    VEHICLE_CLASSES = {
        'car': 2,
        'motorcycle': 3,
        'bus': 5,
        'truck': 7,
    }

    def __init__(self, frame_width: int, frame_height: int, target_classes: List[str]):
        """
        Initialize the detector.

        Args:
            frame_width: Video frame width in pixels
            frame_height: Video frame height in pixels
            target_classes: List of vehicle class names to detect
        """
        self.frame_width = frame_width
        self.frame_height = frame_height
        self.target_classes = target_classes

        # YOLO tracking state (from v3.3 - CRITICAL: preserve for anti-double-counting)
        self.tracked_objects: Dict[int, dict] = {}

        # Persistent sets to track which vehicles have been counted
        # CRITICAL: NEVER clear these - prevents double-counting if ByteTrack reuses IDs
        self.counted_entry_ids: Set[int] = set()
        self.counted_exit_ids: Set[int] = set()

        # Trajectory history length (number of past positions to remember)
        # At 5.5 FPS, need ~15 positions for ~3 seconds of history
        self.trajectory_length = 15

        # Statistics for debugging
        self.stats = {
            'total_detections': 0,
            'tracked_objects': 0,
            'entry_detections': 0,
            'exit_detections': 0,
            'wrong_direction': 0,
        }

    def is_vehicle(self, class_id: int) -> bool:
        """Check if detected class is a vehicle."""
        return class_id in self.VEHICLE_CLASSES.values()

    def get_class_name(self, class_id: int) -> str:
        """Get class name from class ID."""
        for name, id in self.VEHICLE_CLASSES.items():
            if id == class_id:
                return name
        return "unknown"

    def calculate_centroid(self, bbox: tuple) -> Tuple[int, int]:
        """
        Calculate the center point (centroid) of a bounding box.

        Args:
            bbox: (x1, y1, x2, y2) bounding box coordinates

        Returns:
            (center_x, center_y) tuple
        """
        x1, y1, x2, y2 = bbox
        center_x = int((x1 + x2) / 2)
        center_y = int((y1 + y2) / 2)
        return (center_x, center_y)

    def normalized_to_pixel(self, point: dict) -> Tuple[int, int]:
        """
        Convert normalized coordinates (0.0-1.0) to pixel coordinates.

        Args:
            point: {'x': 0.5, 'y': 0.5} normalized coordinates

        Returns:
            (pixel_x, pixel_y) tuple
        """
        x = int(point['x'] * self.frame_width)
        y = int(point['y'] * self.frame_height)
        return (x, y)

    def update_trajectory(self, track_id: int, centroid: Tuple[int, int], class_id: int,
                         confidence: float, bbox: tuple, current_frame: int):
        """
        Update trajectory history for a tracked object.

        Args:
            track_id: YOLO tracking ID
            centroid: Current centroid position
            class_id: Object class ID
            confidence: Detection confidence
            bbox: Bounding box coordinates
            current_frame: Current frame number
        """
        if track_id not in self.tracked_objects:
            # New object
            self.tracked_objects[track_id] = {
                'trajectory': [],  # History of centroids
                'class_id': class_id,
                'confidence': confidence,
                'bbox': bbox,
                'first_seen': current_frame
            }

        # Add current centroid to trajectory
        self.tracked_objects[track_id]['trajectory'].append(centroid)
        self.tracked_objects[track_id]['bbox'] = bbox
        self.tracked_objects[track_id]['confidence'] = confidence
        self.tracked_objects[track_id]['last_seen'] = current_frame

        # Keep only last N positions
        if len(self.tracked_objects[track_id]['trajectory']) > self.trajectory_length:
            self.tracked_objects[track_id]['trajectory'].pop(0)

    def cleanup_old_tracks(self, current_track_ids: set, current_frame: int, max_age_frames: int = 30):
        """
        Remove tracks that haven't been seen for a while.

        CRITICAL: Uses max_age_frames to avoid deleting tracks too early.
        ByteTrack internally remembers IDs for 30 frames, so if a car is occluded briefly,
        we should keep the track alive to prevent double-counting when it reappears.

        CRITICAL: NEVER remove from counted sets! This prevents double-counting if
        ByteTrack reuses a track ID.

        Args:
            current_track_ids: Set of track IDs in current frame
            current_frame: Current frame number
            max_age_frames: Maximum frames to keep a track after it disappears
        """
        tracks_to_remove = []
        for track_id in self.tracked_objects:
            if track_id not in current_track_ids:
                # Track is not in current frame - check if it's old enough to delete
                last_seen = self.tracked_objects[track_id].get('last_seen', current_frame)
                age = current_frame - last_seen

                # Only remove if older than max_age_frames
                if age > max_age_frames:
                    tracks_to_remove.append(track_id)

        for track_id in tracks_to_remove:
            del self.tracked_objects[track_id]
            # CRITICAL: NEVER remove from counted sets!
            # This prevents double-counting if a track ID is reused by ByteTrack
            pass  # Intentionally do nothing - counted IDs persist forever

    def draw_trajectories(self, frame: np.ndarray) -> None:
        """
        Draw trajectory history for all tracked objects on the frame.

        This allows visual debugging of the exact path each car took.

        Args:
            frame: OpenCV image to draw on (modified in place)
        """
        for track_id, track_data in self.tracked_objects.items():
            trajectory = track_data.get('trajectory', [])

            # Need at least 2 points to draw a line
            if len(trajectory) < 2:
                continue

            # Draw trajectory as a faint polyline
            # Color based on whether this track has been counted
            is_counted = track_id in self.counted_entry_ids or track_id in self.counted_exit_ids

            if is_counted:
                # Purple for counted tracks (already triggered event)
                color = (255, 0, 255)  # Purple (BGR)
                thickness = 2
            else:
                # Cyan for active tracking (not yet counted)
                color = (255, 255, 0)  # Cyan (BGR)
                thickness = 1

            # Convert trajectory points to numpy array for polylines
            points = np.array(trajectory, dtype=np.int32).reshape((-1, 1, 2))

            # Draw the trajectory path
            cv2.polylines(frame, [points], False, color, thickness)

            # Draw small circles at each trajectory point
            for i, point in enumerate(trajectory):
                point = tuple(map(int, point))
                # Size varies by position in trajectory (older = smaller)
                radius = max(2, 5 - i) if i < 5 else 2
                cv2.circle(frame, point, radius, color, -1)

            # Draw track ID label at the latest position
            if trajectory:
                latest_pos = tuple(map(int, trajectory[-1]))
                label = f"#{track_id}"
                cv2.putText(frame, label, (latest_pos[0] + 10, latest_pos[1] - 10),
                          cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1)

    def update(self, detections: list, current_frame: int) -> List[dict]:
        """
        Update tracking state and detect directional line crossings.

        V4.0: Uses vector/dot product math to determine crossing direction!

        Detection Strategy:
        1. For each tracked vehicle with trajectory history
        2. Check if trajectory segment intersects any zone line
        3. If it intersects, calculate the normal vector of the zone line
        4. Calculate dot product of vehicle movement with normal vector
        5. Only count if dot product > 0 (crossing in direction of normal)
        6. Generate IN event for entry zones, OUT event for exit zones

        Args:
            detections: YOLOv8 detection results with tracking
            current_frame: Current frame number (for debugging)

        Returns:
            List of crossing events [{'event': 'IN' or 'OUT', 'confidence': ..., 'track_id': ..., 'bbox': ...}]
        """
        # Get current zones from thread-safe global config
        with config_lock:
            zones = detection_config['zones']

        crossing_events = []
        current_track_ids = set()

        for detection in detections:
            # Extract detection data
            x1, y1, x2, y2 = detection.xyxy[0].cpu().numpy()
            class_id = int(detection.cls[0].cpu().numpy())
            confidence = float(detection.conf[0].cpu().numpy())

            # Use YOLO's actual tracking ID
            track_id = int(detection.id[0].cpu().numpy()) if detection.id is not None else None

            # Filter for vehicles only
            if not self.is_vehicle(class_id):
                continue

            # Skip if no tracking ID (ByteTrack hasn't confirmed this detection yet)
            if track_id is None:
                if confidence >= 0.2:  # Only log noteworthy untracked detections
                    class_name = self.get_class_name(class_id)
                    print(f"[TRACK] Untracked {class_name} conf={confidence:.2f} at "
                          f"[{int(x1)},{int(y1)},{int(x2)},{int(y2)}] frame={current_frame}")
                continue

            current_track_ids.add(track_id)
            self.stats['total_detections'] += 1

            # Check if this track was seen before
            is_new_track = track_id not in self.tracked_objects

            # Calculate centroid
            centroid = self.calculate_centroid((x1, y1, x2, y2))
            bbox = (x1, y1, x2, y2)

            # Update trajectory history
            self.update_trajectory(track_id, centroid, class_id, confidence, bbox, current_frame)

            # Get trajectory history
            trajectory = self.tracked_objects[track_id]['trajectory']

            # Need at least 2 positions for detection
            if len(trajectory) < 2:
                continue

            # Check each zone for line crossing
            for zone in zones:
                zone_id = zone['id']
                zone_type = zone['type']
                flip_direction = zone['flipDirection']

                # Determine which counted set to check
                if zone_type == 'entry':
                    already_counted = track_id in self.counted_entry_ids
                    counted_set = self.counted_entry_ids
                else:  # exit
                    already_counted = track_id in self.counted_exit_ids
                    counted_set = self.counted_exit_ids

                # Skip if already counted for this zone type
                if already_counted:
                    continue

                # Convert normalized zone coordinates to pixels
                p1 = self.normalized_to_pixel(zone['p1'])
                p2 = self.normalized_to_pixel(zone['p2'])

                # Check trajectory-based detection (most robust)
                trajectory_crossed = False
                for i in range(len(trajectory) - 1):
                    traj_p1 = trajectory[i]
                    traj_p2 = trajectory[i + 1]

                    # Check if trajectory segment intersects zone line
                    if line_intersection(traj_p1, traj_p2, p1, p2):
                        trajectory_crossed = True
                        break

                if trajectory_crossed:
                    # Calculate normal vector of the zone line
                    normal = get_normal_vector(p1, p2, flip_direction)

                    # Calculate vehicle movement vector (from previous to current)
                    prev_centroid = trajectory[-2]
                    curr_centroid = trajectory[-1]
                    movement = np.array([
                        curr_centroid[0] - prev_centroid[0],
                        curr_centroid[1] - prev_centroid[1]
                    ])

                    # Calculate dot product
                    dp = dot_product(movement, normal)

                    # Only count if crossing in direction of normal (dot product > 0)
                    if dp > 0:
                        # Directional crossing detected!
                        event_type = 'IN' if zone_type == 'entry' else 'OUT'

                        crossing_events.append({
                            'event': event_type,
                            'direction': f'crossed-{zone_type}-line',
                            'confidence': confidence,
                            'track_id': track_id,
                            'bbox': bbox,
                            'detection_method': 'directional',
                            'zone_id': zone_id,
                            'dot_product': dp
                        })

                        # Add to counted set
                        counted_set.add(track_id)

                        if zone_type == 'entry':
                            self.stats['entry_detections'] += 1
                            print(f"[DETECT] 🟢 Car ENTERING [directional] (track_id={track_id}, zone={zone_id}, dp={dp:.2f})")
                        else:
                            self.stats['exit_detections'] += 1
                            print(f"[DETECT] 🔴 Car EXITING [directional] (track_id={track_id}, zone={zone_id}, dp={dp:.2f})")
                    else:
                        # Crossing wrong direction (against normal vector)
                        self.stats['wrong_direction'] += 1
                        print(f"[DETECT] ⚠ Car crossed {zone_type} line WRONG WAY (track_id={track_id}, zone={zone_id}, dp={dp:.2f})")

        # Cleanup old tracks (keep alive longer to match bytetrack_parking.yaml track_buffer=90)
        self.cleanup_old_tracks(current_track_ids, current_frame, max_age_frames=90)

        # Update statistics
        self.stats['tracked_objects'] = len(self.tracked_objects)

        return crossing_events

# =============================================================================
# MAIN APPLICATION
# =============================================================================

def main():
    """Main entry point for the Edge AI script."""

    print("=" * 70)
    print("🚗 Smart Parking System - Edge AI Detection")
    print("   v4.0 with Directional Line Crossing")
    print("=" * 70)

    # Load configuration
    print("\n[CONFIG] Loading configuration...")
    config = load_config()

    # Initialize event buffer with fault tolerance
    print("[CONFIG] Initializing event buffer...")
    event_buffer = EventBuffer(config['buffer_file'])

    # Register cleanup on exit
    atexit.register(event_buffer.save_to_disk)

    # Initialize background HTTP sender
    print("[CONFIG] Starting background HTTP sender...")
    sender = EventSender(
        backend_url=config['backend_url'],
        lot_id=config['lot_id'],
        event_buffer=event_buffer,
        timeout=config.get('request_timeout_seconds', 5),
        retry_interval=config.get('retry_interval_seconds', 2)
    )
    sender.start()

    print("\n[CONFIG] Fetching latest zones from backend API...")
    fetch_latest_config()

    print("[CONFIG] Starting background Heartbeat sender...")
    heartbeat = HeartbeatSender(
        backend_url=config['backend_url'],
        camera_id=config['camera_id'],
        interval=10
    )
    heartbeat.start()

    print("[CONFIG] Starting background Config poller...")
    config_poller = ConfigPoller(interval=60)
    config_poller.start()

    print("[CAPACITY] Starting background Capacity poller...")
    capacity_poller = CapacityPoller(interval=10)
    capacity_poller.start()

    print("=" * 70)

    # Load YOLOv8 model for vehicle detection
    print(f"[MODEL] Loading YOLOv8 model: {config['model_name']}")
    model = YOLO(config['model_name'])

    # Initialize video capture
    print(f"[VIDEO] Opening video source: {config['video_source']}")
    cap = cv2.VideoCapture(config['video_source'])

    if not cap.isOpened():
        print("[ERROR] Failed to open video source!")
        return

    # Get video properties
    frame_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    frame_height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = int(cap.get(cv2.CAP_PROP_FPS)) or 30

    print(f"[VIDEO] Video properties: {frame_width}x{frame_height} @ {fps}fps")

    # Capture and upload first frame as snapshot
    print("[SNAPSHOT] Capturing and uploading first frame...")
    ret, first_frame = cap.read()
    if ret:
        upload_snapshot(first_frame)
        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)  # Reset to beginning
    else:
        print("[SNAPSHOT] Failed to capture first frame")

    # Initialize MQTT client for config hot-reload
    print("[CONFIG] Connecting to MQTT broker for config hot-reload...")
    global mqtt_client
    mqtt_client = connect_mqtt()
    mqtt_client.loop_start()  # Start MQTT loop in background thread

    # Initialize line crossing detector (zones read from global config)
    detector = LineCrossingDetector(
        frame_width=frame_width,
        frame_height=frame_height,
        target_classes=config.get('target_classes', ['car', 'truck', 'bus'])
    )

    # Display current zones
    with config_lock:
        zones = detection_config['zones']

    print(f"[DETECT] Loaded {len(zones)} detection zones:")
    for zone in zones:
        print(f"   - Zone {zone['id']}: type={zone['type']}, "
              f"p1=({zone['p1']['x']:.2f}, {zone['p1']['y']:.2f}), "
              f"p2=({zone['p2']['x']:.2f}, {zone['p2']['y']:.2f}), "
              f"flip={zone['flipDirection']}")

    print(f"[DETECT] Tracking: {', '.join(config.get('target_classes', ['car']))}")

    # ===== PERFORMANCE DIAGNOSTICS =====
    DIAG_INTERVAL = 30  # Report every N frames

    print("\n[SYSTEM] Starting detection loop.")
    print("\n" + "=" * 70)
    print("  SYSTEM CONFIGURATION SUMMARY")
    print("-" * 70)
    print(f"  Video source:   {config['video_source']}")
    print(f"  Resolution:     {frame_width}x{frame_height}")
    print(f"  Model:          {config['model_name']}")
    print(f"  Confidence:     {config.get('confidence_threshold', 0.5)}")
    print(f"  Target classes: {config.get('target_classes', ['car'])}")
    print(f"  Lot ID:         {config['lot_id']}")
    print(f"  Camera ID:      {config['camera_id']}")
    print(f"  MQTT broker:    {CONFIG.get('mqtt_broker','localhost')}:{CONFIG.get('mqtt_port',1883)}")
    print(f"  Backend:        {config['backend_url']}")
    print(f"  Diag interval:  every {DIAG_INTERVAL} frames")
    print("=" * 70)
    print("  CONTROLS: q=Quit | p=Pause | n=Next frame | c=Continue")
    print("=" * 70 + "\n")

    # Main detection loop
    frame_count = 0
    fps_start_time = time.time()
    fps_frame_count = 0
    current_fps = 0.0
    paused = False

    # Diagnostic counters
    diag_capture_times = []
    diag_inference_times = []
    diag_total_times = []
    diag_detections_count = []
    diag_events_in = 0
    diag_events_out = 0
    diag_frame_drops = 0
    diag_start_time = time.time()

    # Initialize VideoWriter for saving debug output
    video_fps = int(cap.get(cv2.CAP_PROP_FPS)) or 30
    fourcc = cv2.VideoWriter_fourcc(*'mp4v')
    debug_output_path = os.path.join(os.path.dirname(__file__), 'debug_output.mp4')
    video_writer = cv2.VideoWriter(debug_output_path, fourcc, video_fps, (frame_width, frame_height))

    if not video_writer.isOpened():
        print(f"[WARNING] Failed to initialize video writer for {debug_output_path}")
        video_writer = None

    # Configure display window
    window_name = "Smart Parking Detection"
    cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)

    # Calculate display size (maintain aspect ratio, fit on screen)
    display_width = 1280
    display_height = 720
    cv2.resizeWindow(window_name, display_width, display_height)

    print(f"[DISPLAY] Window configured: {display_width}x{display_height} (frame remains at {frame_width}x{frame_height})")

    try:
        while True:
            loop_start = time.time()

            # Read frame from video
            t_cap_start = time.time()
            ret, frame = cap.read()
            t_cap_end = time.time()

            if not ret:
                diag_frame_drops += 1
                if diag_frame_drops > 10:
                    print("[VIDEO] Too many consecutive frame drops — stream lost")
                    break
                print(f"[VIDEO] Frame drop #{diag_frame_drops} — retrying...")
                time.sleep(0.1)
                continue

            diag_frame_drops = 0  # Reset on successful read
            frame_count += 1
            fps_frame_count += 1
            diag_capture_times.append(t_cap_end - t_cap_start)

            # Calculate FPS every 30 frames
            if fps_frame_count >= 30:
                elapsed_time = time.time() - fps_start_time
                current_fps = fps_frame_count / elapsed_time if elapsed_time > 0 else 0.0
                fps_frame_count = 0
                fps_start_time = time.time()

            # Preprocess: enhance contrast for better detection of small/toy vehicles
            # CLAHE on luminance channel preserves color while boosting local contrast
            lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
            clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
            lab[:, :, 0] = clahe.apply(lab[:, :, 0])
            enhanced_frame = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)

            # Run YOLOv8 inference with ByteTrack
            # COCO vehicle classes: 2=car, 3=motorcycle, 5=bus, 7=truck
            t_infer_start = time.time()
            results = model.track(
                enhanced_frame,
                persist=True,
                verbose=False,
                conf=config.get('confidence_threshold', 0.5),
                tracker="bytetrack_parking.yaml",
                classes=[2, 3, 5, 7],  # car, motorcycle, bus, truck
                imgsz=640  # Force full resolution processing for small objects
            )
            t_infer_end = time.time()
            diag_inference_times.append(t_infer_end - t_infer_start)

            # Process detections for line crossings
            counted_vehicles = []
            num_detections = 0
            if results and len(results) > 0:
                detections = results[0].boxes
                num_detections = len(detections)

                # Log individual detections (first 60 frames, then every 100 frames)
                if num_detections > 0 and (frame_count <= 60 or frame_count % 100 == 0):
                    for i, box in enumerate(detections):
                        cls_id = int(box.cls[0]) if box.cls is not None else -1
                        conf = float(box.conf[0]) if box.conf is not None else 0
                        track_id = int(box.id[0]) if box.id is not None else -1
                        cls_name = model.names.get(cls_id, f"cls{cls_id}")
                        print(f"[DET] frame={frame_count} | #{i} {cls_name}(id:{cls_id}) "
                              f"conf={conf:.2f} track={track_id} "
                              f"box=[{int(box.xyxy[0][0])},{int(box.xyxy[0][1])},{int(box.xyxy[0][2])},{int(box.xyxy[0][3])}]")

                if len(detections) > 0:
                    # Detect line crossings
                    crossing_events = detector.update(detections, frame_count)

                    # Create and buffer events for each crossing
                    for event_data in crossing_events:
                        # Store for visual feedback
                        if 'bbox' in event_data:
                            counted_vehicles.append({
                                'bbox': event_data['bbox'],
                                'event': event_data['event'],
                                'zone_id': event_data.get('zone_id', 'unknown'),
                                'dot_product': event_data.get('dot_product', 0.0)
                            })

                        # Log crossing event
                        print(f"[CROSSING] {event_data['event']} | "
                              f"track={event_data.get('track_id','?')} | "
                              f"zone={event_data.get('zone_id','?')} | "
                              f"conf={event_data['confidence']:.2f} | "
                              f"dot={event_data.get('dot_product',0):.2f} | "
                              f"frame={frame_count}")

                        # Generate unique ID for each event
                        event_id = str(uuid.uuid4())

                        # Capture vehicle image from current frame
                        image_base64 = None
                        if 'bbox' in event_data:
                            image_base64 = capture_vehicle_image(frame, event_data['bbox'], padding=20)
                            if image_base64:
                                print(f"[IMAGE] Captured vehicle snapshot for event {event_id}")

                        # Create event payload
                        event = {
                            'event_id': event_id,
                            'event': event_data['event'],
                            'timestamp': datetime.now().isoformat(),
                            'confidence': event_data['confidence'],
                            'lot_id': config['lot_id'],
                            'camera_id': config['camera_id'],
                            'track_id': event_data.get('track_id'),
                            'image_base64': image_base64
                        }

                        # Buffer event for background sending
                        event_buffer.add_event(event)

                        # Track events for diagnostics
                        if event_data['event'] == 'IN':
                            diag_events_in += 1
                        else:
                            diag_events_out += 1

            # Track detections count
            diag_detections_count.append(num_detections)

            # Record total loop time
            diag_total_times.append(time.time() - loop_start)

            # ===== PERFORMANCE DIAGNOSTIC REPORT (every DIAG_INTERVAL frames) =====
            if frame_count % DIAG_INTERVAL == 0 and len(diag_capture_times) > 0:
                avg_capture = sum(diag_capture_times) / len(diag_capture_times) * 1000
                avg_infer = sum(diag_inference_times) / len(diag_inference_times) * 1000
                avg_total = sum(diag_total_times) / len(diag_total_times) * 1000
                max_capture = max(diag_capture_times) * 1000
                max_infer = max(diag_inference_times) * 1000
                avg_det = sum(diag_detections_count) / len(diag_detections_count)
                elapsed_since_start = time.time() - diag_start_time

                print("\n" + "=" * 60)
                print(f"  PERFORMANCE DIAGNOSTICS (Frame {frame_count})")
                print(f"  Uptime: {elapsed_since_start:.0f}s | Events: IN={diag_events_in} OUT={diag_events_out}")
                print("-" * 60)
                print(f"  FPS (real):     {current_fps:.1f}")
                print(f"  Capture:        avg={avg_capture:.1f}ms | max={max_capture:.1f}ms")
                print(f"  Inference:      avg={avg_infer:.1f}ms | max={max_infer:.1f}ms")
                print(f"  Total/frame:    avg={avg_total:.1f}ms | budget={1000/max(current_fps,1):.1f}ms")
                print(f"  Detections:     avg={avg_det:.1f} objects/frame")
                print(f"  Tracked:        {detector.stats['tracked_objects']} active objects")
                print(f"  Buffer:         {event_buffer.pending_count()} pending events")

                # Bottleneck analysis
                if avg_capture > avg_infer * 2:
                    print(f"  BOTTLENECK:     NETWORK (capture {avg_capture:.0f}ms >> inference {avg_infer:.0f}ms)")
                    print(f"                  -> Stream latency high. Check WiFi signal/bandwidth.")
                elif avg_infer > avg_capture * 2:
                    print(f"  BOTTLENECK:     GPU/CPU (inference {avg_infer:.0f}ms >> capture {avg_capture:.0f}ms)")
                    print(f"                  -> Consider lowering resolution or confidence threshold.")
                else:
                    print(f"  BOTTLENECK:     BALANCED (capture~inference)")

                # FPS health
                if current_fps < 5:
                    print(f"  STATUS:         CRITICAL - FPS too low for reliable detection")
                elif current_fps < 10:
                    print(f"  STATUS:         WARNING - May miss fast vehicles")
                elif current_fps < 15:
                    print(f"  STATUS:         ACCEPTABLE")
                else:
                    print(f"  STATUS:         GOOD")

                print("=" * 60)

                # Reset interval counters
                diag_capture_times.clear()
                diag_inference_times.clear()
                diag_total_times.clear()
                diag_detections_count.clear()

            # Draw detection zones on frame
            annotated_frame = results[0].plot() if results else frame.copy()

            # Get current zones (thread-safe, may update via MQTT)
            with config_lock:
                zones = detection_config['zones']

            # Draw all zones
            for zone in zones:
                # Convert normalized coordinates to pixels
                p1 = detector.normalized_to_pixel(zone['p1'])
                p2 = detector.normalized_to_pixel(zone['p2'])

                # Determine color based on zone type
                if zone['type'] == 'entry':
                    color = (0, 255, 0)  # Green
                    label = "ENTRY"
                else:  # exit
                    color = (0, 0, 255)  # Red
                    label = "EXIT"

                # Draw zone line
                cv2.line(annotated_frame, p1, p2, color, 2)

                # Draw label at midpoint
                midpoint = ((p1[0] + p2[0]) // 2, (p1[1] + p2[1]) // 2)
                cv2.putText(annotated_frame, label,
                          (midpoint[0] - 20, midpoint[1] - 10),
                          cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)

                # Draw endpoints
                cv2.circle(annotated_frame, p1, 5, color, -1)
                cv2.circle(annotated_frame, p2, 5, color, -1)

                # Draw directional arrow at midpoint
                normal = get_normal_vector(p1, p2, zone['flipDirection'])
                arrow_length = 30

                # Arrow start and end points
                arrow_start = midpoint
                arrow_end = (
                    int(midpoint[0] + normal[0] * arrow_length),
                    int(midpoint[1] + normal[1] * arrow_length)
                )

                # Draw arrow line
                cv2.arrowedLine(annotated_frame, arrow_start, arrow_end, color, 3,
                               tipLength=0.3)

            # Visual feedback: Highlight counted vehicles with colored boxes
            for vehicle in counted_vehicles:
                x1, y1, x2, y2 = vehicle['bbox']
                x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)

                if vehicle['event'] == 'IN':
                    # Green box for ENTRY
                    color = (0, 255, 0)
                    label = f"IN! [{vehicle['zone_id']}]"
                else:
                    # Red box for EXIT
                    color = (0, 0, 255)
                    label = f"OUT! [{vehicle['zone_id']}]"

                # Draw thick colored box around counted vehicle
                cv2.rectangle(annotated_frame, (x1, y1), (x2, y2), color, 4)

                # Draw label with zone ID and dot product
                dp = vehicle.get('dot_product', 0.0)
                label_text = f"{label} dp:{dp:.1f}"
                cv2.putText(annotated_frame, label_text, (x1, y1 - 10),
                          cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)

            # Draw trajectory history for all tracked objects
            detector.draw_trajectories(annotated_frame)

            # Draw FPS and stats overlay (top-left corner)
            stats = detector.stats

            # Background box for stats
            overlay_height = 140
            cv2.rectangle(annotated_frame, (10, 10), (350, overlay_height), (0, 0, 0), -1)
            cv2.rectangle(annotated_frame, (10, 10), (350, overlay_height), (255, 255, 255), 2)

            # FPS display
            fps_color = (0, 255, 0) if current_fps >= 20 else (0, 165, 255) if current_fps >= 10 else (0, 0, 255)
            cv2.putText(annotated_frame, f"FPS: {current_fps:.1f}", (20, 40),
                      cv2.FONT_HERSHEY_SIMPLEX, 1.0, fps_color, 2)

            # Frame count
            cv2.putText(annotated_frame, f"Frame: {frame_count}", (20, 70),
                      cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)

            # Tracking stats
            cv2.putText(annotated_frame, f"Tracking: {stats['tracked_objects']} objects", (20, 95),
                      cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)

            # Detection method breakdown
            entry_pct = (stats['entry_detections'] / max(stats['total_detections'], 1)) * 100
            exit_pct = (stats['exit_detections'] / max(stats['total_detections'], 1)) * 100
            wrong_pct = (stats['wrong_direction'] / max(stats['total_detections'], 1)) * 100

            cv2.putText(annotated_frame, f"Entry: {stats['entry_detections']} ({entry_pct:.1f}%)", (20, 120),
                      cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
            cv2.putText(annotated_frame, f"Exit: {stats['exit_detections']} ({exit_pct:.1f}%)", (180, 120),
                      cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1)

            # Draw PAUSED indicator if in pause mode
            if paused:
                cv2.rectangle(annotated_frame, (frame_width - 150, 10), (frame_width - 10, 50), (0, 0, 0), -1)
                cv2.rectangle(annotated_frame, (frame_width - 150, 10), (frame_width - 10, 50), (255, 255, 255), 2)
                cv2.putText(annotated_frame, "PAUSED", (frame_width - 140, 40),
                          cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 165, 255), 2)

            # Write frame to debug video
            if video_writer:
                video_writer.write(annotated_frame)

            # Display frame
            cv2.imshow("Smart Parking Detection", annotated_frame)

            # Enhanced keyboard controls for debugging
            if paused:
                # While paused, wait indefinitely for user input
                key = cv2.waitKey(0) & 0xFF

                if key == ord('q'):
                    print("\n[SYSTEM] Quit signal received")
                    break
                elif key == ord('p'):
                    paused = False
                    print(f"[DEBUG] ▶ Resumed at frame {frame_count}")
                elif key == ord('c'):
                    paused = False
                    print(f"[DEBUG] ▶ Continuing playback at frame {frame_count}")
                elif key == ord('n'):
                    print(f"[DEBUG] ⏭ Stepped to frame {frame_count + 1}")
                else:
                    print(f"[DEBUG] ⏸ Paused at frame {frame_count} (Press: n=Next, c=Continue, p=Toggle, q=Quit)")
            else:
                # Normal playback - check for pause command
                key = cv2.waitKey(1) & 0xFF

                if key == ord('q'):
                    print("\n[SYSTEM] Quit signal received")
                    break
                elif key == ord('p'):
                    paused = True
                    print(f"[DEBUG] ⏸ Paused at frame {frame_count} (Press: n=Next, c=Continue)")

    except KeyboardInterrupt:
        print("\n[SYSTEM] Interrupted by user")

    except Exception as e:
        print(f"\n[ERROR] Fatal error in detection loop: {e}")
        import traceback
        traceback.print_exc()

    finally:
        # Cleanup
        print("\n[SYSTEM] Shutting down...")

        # Release video writer
        if video_writer:
            video_writer.release()
            print(f"[VIDEO] Debug output saved to: {debug_output_path}")

        # Shutdown background sender
        sender.stop()
        
        # Shutdown heartbeat sender
        if 'heartbeat' in locals():
            heartbeat.stop()

        # Shutdown MQTT client
        if mqtt_client:
            mqtt_client.loop_stop()
            mqtt_client.disconnect()
            print("[MQTT] Disconnected from broker")

        cap.release()
        cv2.destroyAllWindows()

if __name__ == "__main__":
    main()
