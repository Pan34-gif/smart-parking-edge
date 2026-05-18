"""
Camera Worker - Per-camera processing thread.
Each worker opens its own VideoCapture, has its own LineCrossingDetector,
and shares the YOLO model (with a threading.Lock around inference).
"""

import cv2
import uuid
import time
import base64
import logging
import threading
import numpy as np
import requests
from datetime import datetime

logger = logging.getLogger(__name__)


class CameraWorker(threading.Thread):
    """
    Per-camera detection thread.

    Each camera runs independently:
    - Own VideoCapture (stream connection)
    - Own LineCrossingDetector (independent entry/exit state)
    - Shared YOLO model (locked during inference)
    - Reports events to shared event_buffer
    """

    def __init__(
        self,
        camera_config: dict,
        model,
        inference_lock: threading.Lock,
        event_buffer,
        backend_url: str,
        global_config: dict,
    ):
        super().__init__(daemon=True)
        self.camera_id = camera_config['camera_id']
        self.camera_name = camera_config.get('name', self.camera_id[:8])
        self.stream_url = camera_config['stream_url']
        self.lot_id = camera_config['lot_id']
        self.zones = camera_config.get('zones', [])
        self.entry_line = camera_config.get('entry_line')
        self.exit_line = camera_config.get('exit_line')
        self.model = model
        self.inference_lock = inference_lock
        self.event_buffer = event_buffer
        self.backend_url = backend_url
        self.global_config = global_config
        self.running = False
        self.detector = None
        self.frame_count = 0
        self.fps = 0
        self._tag = f"[CAM:{self.camera_name}]"

    def run(self):
        """Main per-camera processing loop."""
        self.running = True
        logger.info(f"{self._tag} Starting worker for {self.stream_url}")

        # Import LineCrossingDetector from main module
        import sys, os
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from main import LineCrossingDetector

        # Open video stream with timeout settings
        cap = cv2.VideoCapture(self.stream_url, cv2.CAP_FFMPEG)
        cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000)
        cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000)
        if not cap.isOpened():
            logger.error(f"{self._tag} Failed to open stream: {self.stream_url}")
            self.running = False
            return

        frame_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        frame_height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        logger.info(f"{self._tag} Stream opened: {frame_width}x{frame_height}")

        # Upload first frame as snapshot
        ret, first_frame = cap.read()
        if ret:
            self._upload_snapshot(first_frame)

        # Send per-camera heartbeat
        self._start_heartbeat()

        # Build zones from camera config
        zones = self._build_zones()

        # Initialize detector
        self.detector = LineCrossingDetector(
            frame_width=frame_width,
            frame_height=frame_height,
            target_classes=self.global_config.get('target_classes', ['car', 'truck', 'bus']),
        )
        # Set zones in the global detection_config for this camera
        # (LineCrossingDetector reads zones from the global config on each update)
        from main import detection_config, config_lock
        with config_lock:
            detection_config['zones'] = zones

        logger.info(f"{self._tag} Detector initialized with {len(zones)} zones")

        # Import visualization helpers from main
        from main import get_normal_vector

        # Start config polling thread (updates zones from backend)
        self._start_config_poller()

        # Detection loop
        fps_start = time.time()
        fps_count = 0
        conf_threshold = self.global_config.get('confidence_threshold', 0.25)

        # Setup display window for debugging/testing (ASCII name to avoid OpenCV Unicode issues)
        window_name = f"Smart Parking - Camera {self.camera_id[:8]}"
        cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(window_name, 960, 720)

        while self.running:
            ret, frame = cap.read()
            if not ret:
                logger.warning(f"{self._tag} Stream read failed, reconnecting...")
                cap.release()
                # Keep window responsive during reconnection wait
                for _ in range(20):  # 2 seconds total (20 x 100ms)
                    cv2.waitKey(100)
                    if not self.running:
                        break
                # Reconnect with timeout to avoid long blocking
                cap = cv2.VideoCapture(self.stream_url, cv2.CAP_FFMPEG)
                cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000)
                cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000)
                continue

            self.frame_count += 1
            fps_count += 1

            # FPS calculation
            if fps_count >= 30:
                elapsed = time.time() - fps_start
                self.fps = fps_count / elapsed if elapsed > 0 else 0
                fps_start = time.time()
                fps_count = 0

            # YOLOv8 inference (locked — shared model)
            with self.inference_lock:
                results = self.model.track(
                    frame,
                    persist=True,
                    conf=conf_threshold,
                    classes=[2, 3, 5, 7],  # car, motorcycle, bus, truck
                    verbose=False,
                    tracker="bytetrack_parking.yaml",
                )

            # Pass raw YOLO boxes to detector (it expects Boxes objects, not dicts)
            crossing_events = []
            if results and results[0].boxes is not None and len(results[0].boxes) > 0:
                detections = results[0].boxes
                crossing_events = self.detector.update(detections, self.frame_count)

            # Process crossing events
            for crossing in crossing_events:
                event_type = crossing['event']  # 'IN' or 'OUT'
                self._send_event(frame, crossing, event_type)

            # ─── Visualization ───────────────────────────────────────
            # Draw YOLO annotations
            annotated_frame = results[0].plot() if results else frame.copy()

            # Draw detection zones
            with config_lock:
                current_zones = detection_config['zones']

            for zone in current_zones:
                p1 = self.detector.normalized_to_pixel(zone['p1'])
                p2 = self.detector.normalized_to_pixel(zone['p2'])

                if zone['type'] == 'entry':
                    color = (0, 255, 0)  # Green
                    label = "ENTRY"
                else:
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

                # Draw directional arrow
                normal = get_normal_vector(p1, p2, zone['flipDirection'])
                arrow_length = 30
                arrow_end = (
                    int(midpoint[0] + normal[0] * arrow_length),
                    int(midpoint[1] + normal[1] * arrow_length)
                )
                cv2.arrowedLine(annotated_frame, midpoint, arrow_end, color, 3, tipLength=0.3)

            # Highlight crossing events on frame
            for crossing in crossing_events:
                if 'bbox' in crossing:
                    bx1, by1, bx2, by2 = [int(v) for v in crossing['bbox']]
                    ev_color = (0, 255, 0) if crossing['event'] == 'IN' else (0, 0, 255)
                    cv2.rectangle(annotated_frame, (bx1, by1), (bx2, by2), ev_color, 4)
                    cv2.putText(annotated_frame, f"{crossing['event']}!",
                                (bx1, by1 - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, ev_color, 2)

            # Draw FPS overlay
            fps_color = (0, 255, 0) if self.fps >= 10 else (0, 165, 255) if self.fps >= 5 else (0, 0, 255)
            cv2.rectangle(annotated_frame, (10, 10), (280, 80), (0, 0, 0), -1)
            cv2.putText(annotated_frame, f"FPS: {self.fps:.1f}", (20, 40),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, fps_color, 2)
            cv2.putText(annotated_frame, f"Frame: {self.frame_count}", (20, 65),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)

            # Show frame
            cv2.imshow(window_name, annotated_frame)
            key = cv2.waitKey(1) & 0xFF
            if key == ord('q'):
                logger.info(f"{self._tag} Quit key pressed")
                self.running = False

        cap.release()
        cv2.destroyWindow(window_name)
        logger.info(f"{self._tag} Worker stopped")

    def stop(self):
        """Signal worker to stop."""
        self.running = False

    def _build_zones(self) -> list:
        """Build zone config from camera config (zones or entry/exit lines)."""
        if self.zones and isinstance(self.zones, list) and len(self.zones) > 0:
            return self.zones

        # Fallback: build zones from entry_line and exit_line
        zones = []
        if self.entry_line and len(self.entry_line) >= 2:
            zones.append({
                'id': f'{self.camera_id[:8]}-entry',
                'type': 'entry',
                'p1': {'x': self.entry_line[0][0], 'y': self.entry_line[0][1]},
                'p2': {'x': self.entry_line[1][0], 'y': self.entry_line[1][1]},
                'flipDirection': False,
            })
        if self.exit_line and len(self.exit_line) >= 2:
            zones.append({
                'id': f'{self.camera_id[:8]}-exit',
                'type': 'exit',
                'p1': {'x': self.exit_line[0][0], 'y': self.exit_line[0][1]},
                'p2': {'x': self.exit_line[1][0], 'y': self.exit_line[1][1]},
                'flipDirection': False,
            })

        if not zones:
            # Default zones if nothing configured
            zones = [
                {'id': 'entry-default', 'type': 'entry',
                 'p1': {'x': 0.0, 'y': 0.3}, 'p2': {'x': 1.0, 'y': 0.3}, 'flipDirection': False},
                {'id': 'exit-default', 'type': 'exit',
                 'p1': {'x': 0.0, 'y': 0.5}, 'p2': {'x': 1.0, 'y': 0.5}, 'flipDirection': False},
            ]
        return zones

    def _send_event(self, frame, crossing: dict, event_type: str):
        """Create and buffer a parking event."""
        try:
            # Crop vehicle from frame
            bbox = crossing.get('bbox', (0, 0, 100, 100))
            x1, y1, x2, y2 = [int(v) for v in bbox]
            vehicle_crop = frame[max(0,y1):y2, max(0,x1):x2]
            _, buffer = cv2.imencode('.jpg', vehicle_crop, [cv2.IMWRITE_JPEG_QUALITY, 70])
            image_b64 = f"data:image/jpeg;base64,{base64.b64encode(buffer).decode('utf-8')}"
        except Exception:
            image_b64 = None

        event = {
            'event_id': str(uuid.uuid4()),
            'event': event_type,
            'timestamp': datetime.utcnow().isoformat() + 'Z',
            'confidence': crossing.get('confidence', 0.5),
            'lot_id': self.lot_id,
            'camera_id': self.camera_id,
            'track_id': crossing.get('track_id', 0),
            'image_base64': image_b64,
        }

        if self.event_buffer:
            self.event_buffer.add_event(event)
            logger.info(f"{self._tag} {event_type} event: track={crossing.get('track_id')} conf={crossing.get('confidence', 0):.2f}")

    def _upload_snapshot(self, frame: np.ndarray):
        """Upload first frame as camera snapshot."""
        try:
            _, buffer = cv2.imencode('.jpg', frame)
            image_b64 = f"data:image/jpeg;base64,{base64.b64encode(buffer).decode('utf-8')}"
            url = f"{self.backend_url}/cameras/{self.camera_id}/snapshot"
            requests.post(url, json={'image_base64': image_b64}, timeout=10)
            logger.info(f"{self._tag} Snapshot uploaded")
        except Exception as e:
            logger.warning(f"{self._tag} Snapshot upload failed: {e}")

    def _start_heartbeat(self):
        """Start per-camera heartbeat thread."""
        def heartbeat_loop():
            while self.running:
                try:
                    requests.post(
                        f"{self.backend_url}/cameras/{self.camera_id}/heartbeat",
                        timeout=5,
                    )
                except Exception:
                    pass
                time.sleep(10)

        t = threading.Thread(target=heartbeat_loop, daemon=True)
        t.start()

    def _start_config_poller(self):
        """Poll backend for zone config changes (hot-reload from frontend)."""
        from main import detection_config, config_lock

        def poll_loop():
            while self.running:
                time.sleep(10)
                try:
                    url = f"{self.backend_url}/cameras/{self.camera_id}/config"
                    resp = requests.get(url, timeout=10)
                    if resp.status_code == 200:
                        data = resp.json()
                        new_zones = data.get('zones')
                        if new_zones and isinstance(new_zones, list):
                            with config_lock:
                                if detection_config['zones'] != new_zones:
                                    detection_config['zones'] = new_zones
                                    logger.info(f"{self._tag} Zones updated from backend ({len(new_zones)} zones)")
                except Exception as e:
                    logger.debug(f"{self._tag} Config poll failed: {e}")

        t = threading.Thread(target=poll_loop, daemon=True)
        t.start()
        logger.info(f"{self._tag} Config poller started (every 10s)")
