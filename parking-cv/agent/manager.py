"""
Camera Manager - Orchestrates multiple camera workers sharing a single YOLO model.
Polls backend for camera changes and starts/stops workers accordingly.
"""

import threading
import time
import logging
from typing import Dict

from processing.camera_worker import CameraWorker

logger = logging.getLogger(__name__)


class CameraManager:
    """
    Manages multiple CameraWorker threads sharing a single YOLO model.

    Architecture:
    - Single YOLO model loaded once (memory efficient)
    - inference_lock ensures only one camera infers at a time (thread safety)
    - Workers are added/removed based on activated cameras from backend
    """

    def __init__(self, model, event_buffer, backend_url: str, global_config: dict):
        self.model = model
        self.inference_lock = threading.Lock()
        self.event_buffer = event_buffer
        self.backend_url = backend_url
        self.global_config = global_config
        self.workers: Dict[str, CameraWorker] = {}

    def update_cameras(self, cameras: list):
        """
        Sync workers with the list of activated cameras.
        Starts new workers, stops removed ones.
        """
        active_ids = {c['camera_id'] for c in cameras}

        # Stop workers for cameras no longer active
        for cam_id in list(self.workers.keys()):
            if cam_id not in active_ids:
                logger.info(f"Stopping worker for removed camera {cam_id}")
                self.workers[cam_id].stop()
                del self.workers[cam_id]

        # Start workers for new cameras
        for cam in cameras:
            cam_id = cam['camera_id']
            if cam_id not in self.workers:
                logger.info(f"Starting worker for camera '{cam.get('name', cam_id[:8])}' ({cam['stream_url']})")
                worker = CameraWorker(
                    camera_config=cam,
                    model=self.model,
                    inference_lock=self.inference_lock,
                    event_buffer=self.event_buffer,
                    backend_url=self.backend_url,
                    global_config=self.global_config,
                )
                worker.start()
                self.workers[cam_id] = worker

    def get_status(self) -> dict:
        """Get status of all camera workers."""
        status = {}
        for cam_id, worker in self.workers.items():
            status[cam_id] = {
                'name': worker.camera_name,
                'running': worker.running,
                'fps': round(worker.fps, 1),
                'frames': worker.frame_count,
            }
        return status

    def stop_all(self):
        """Stop all camera workers."""
        for cam_id, worker in self.workers.items():
            logger.info(f"Stopping worker {cam_id}")
            worker.stop()
        self.workers.clear()
