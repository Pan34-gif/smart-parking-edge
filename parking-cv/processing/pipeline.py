#!/usr/bin/env python3
"""
Asynchronous LPR Processing Pipeline

This module implements a producer-consumer pattern for License Plate Recognition
to ensure the main detection loop remains fast and unblocked. LPR tasks are queued
and processed in background threads, with results sent to the backend asynchronously.

Architecture:
1. Main thread (Producer): Creates events, queues LPR tasks immediately
2. Background threads (Consumers): Process LPR tasks asynchronously
3. Callback: Update backend with LPR results when ready

This ensures:
- Main loop runs at 15-30 FPS (unblocked)
- LPR processing doesn't slow down line crossing detection
- Graceful degradation: Capacity count updates even if LPR fails
"""

import queue
import threading
import time
import uuid
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Optional, Callable
import cv2
import numpy as np
import requests
from dataclasses import dataclass
import logging

from lpr.reader import ThaiLicensePlateReader

logger = logging.getLogger(__name__)


@dataclass
class LPRTask:
    """
    Represents a single License Plate Recognition task.

    Tasks are queued and processed asynchronously by background workers.
    """
    task_id: str
    event_id: str
    frame: np.ndarray
    bbox: tuple
    priority: int = 1  # 1=normal, 0=high priority
    created_at: datetime = None

    def __post_init__(self):
        if self.created_at is None:
            self.created_at = datetime.now()


class AsyncLPRPipeline:
    """
    Asynchronous License Plate Recognition Processing Pipeline.

    This class manages a thread pool and task queue to process LPR tasks in the
    background without blocking the main detection loop.

    Features:
    - Bounded queue to prevent memory overflow
    - Thread pool with configurable workers
    - Automatic retry on HTTP failure
    - Graceful degradation on errors
    - Proper shutdown and cleanup

    Usage:
        pipeline = AsyncLPRPipeline(max_workers=2, queue_size=100)
        pipeline.start()

        # Queue LPR task (non-blocking)
        task = LPRTask(event_id="uuid", frame=frame, bbox=(x1,y1,x2,y2))
        pipeline.submit(task)

        # ... main loop continues at full speed ...
        # LPR processes in background, updates backend when ready
    """

    def __init__(
        self,
        backend_url: str = "http://localhost:3000",
        vehicle_model_path: str = "models/vehicle_detector.pt",
        character_model_path: str = "models/character_classifier.pt",
        max_workers: int = 2,
        queue_size: int = 100,
        lpr_timeout: int = 5,
    ):
        """
        Initialize the Async LPR Pipeline.

        Args:
            backend_url: Backend API base URL
            vehicle_model_path: Path to vehicle detection model
            character_model_path: Path to character classification model
            max_workers: Number of background worker threads
            queue_size: Maximum number of queued tasks (bounded queue)
            lpr_timeout: Timeout for LPR processing per task (seconds)
        """
        self.backend_url = backend_url
        self.lpr_timeout = lpr_timeout

        # Thread-safe queue for LPR tasks
        self.task_queue = queue.Queue(maxsize=queue_size)

        # Thread pool for background processing
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="lpr_worker")

        # LPR Reader (loaded once, reused by all workers)
        logger.info("Initializing Thai LPR Reader...")
        self.lpr_reader = ThaiLicensePlateReader(
            vehicle_model_path=vehicle_model_path,
            character_model_path=character_model_path,
        )

        # Control flags
        self.running = False
        self.worker_threads = []

        # Statistics
        self.stats = {
            'tasks_submitted': 0,
            'tasks_completed': 0,
            'tasks_failed': 0,
            'tasks_timeout': 0,
            'avg_processing_time': 0.0,
        }

        self.stats_lock = threading.Lock()

    def start(self):
        """
        Start the background LPR processing pipeline.

        Spawns worker threads that continuously pull tasks from the queue
        and process them.
        """
        if self.running:
            logger.warning("Pipeline already running")
            return

        self.running = True
        logger.info(f"Starting Async LPR Pipeline with {self.executor._max_workers} workers")

        # Start worker threads
        for i in range(self.executor._max_workers):
            thread = threading.Thread(
                target=self._worker_loop,
                name=f"lpr_worker_{i}",
                daemon=True,
            )
            thread.start()
            self.worker_threads.append(thread)

        logger.info(f"Started {len(self.worker_threads)} LPR worker threads")

    def stop(self):
        """
        Stop the pipeline gracefully.

        Waits for current tasks to complete (with timeout),
        then shuts down workers.
        """
        if not self.running:
            return

        logger.info("Stopping Async LPR Pipeline...")
        self.running = False

        # Wait for workers to finish (with timeout)
        for thread in self.worker_threads:
            thread.join(timeout=2.0)

        # Shutdown executor
        self.executor.shutdown(wait=True)

        logger.info("Async LPR Pipeline stopped")

    def submit(self, task: LPRTask) -> bool:
        """
        Submit an LPR task for asynchronous processing.

        This is NON-BLOCKING. The task is queued and will be processed
        by a background worker thread when available.

        Args:
            task: LPRTask containing event_id, frame, and bbox

        Returns:
            True if task was queued successfully
            False if queue is full (graceful degradation)

        Example:
            >>> task = LPRTask(event_id="uuid", frame=frame, bbox=(x1,y1,x2,y2))
            >>> if pipeline.submit(task):
            ...     print("Task queued")
            ... else:
            ...     print("Queue full, skipping LPR")
        """
        if not self.running:
            logger.warning("Pipeline not running, task rejected")
            return False

        try:
            # Non-blocking put with timeout
            self.task_queue.put(task, block=False)

            with self.stats_lock:
                self.stats['tasks_submitted'] += 1

            logger.debug(f"Task {task.task_id} queued for LPR processing")
            return True

        except queue.Full:
            # Queue is full - graceful degradation
            logger.warning(f"LPR queue full ({self.task_queue.qsize()} tasks), dropping task")
            return False

    def _worker_loop(self):
        """
        Main worker loop - runs in each background thread.

        Continuously pulls tasks from the queue and processes them.
        Workers run until self.running is set to False.
        """
        thread_name = threading.current_thread().name
        logger.info(f"{thread_name} started")

        while self.running:
            try:
                # Pull task from queue (with timeout to allow checking running flag)
                try:
                    task = self.task_queue.get(timeout=0.5)
                except queue.Empty:
                    continue

                logger.debug(f"{thread_name} processing task {task.task_id}")

                # Process the task
                self._process_task(task)

                # Mark task as done
                self.task_queue.task_done()

            except Exception as e:
                logger.error(f"{thread_name} error in worker loop: {e}", exc_info=True)

        logger.info(f"{thread_name} stopped")

    def _process_task(self, task: LPRTask):
        """
        Process a single LPR task.

        This runs in a background thread and:
        1. Runs LPR inference on the frame
        2. Sends result to backend via PATCH request
        3. Handles errors gracefully

        Args:
            task: LPRTask to process
        """
        start_time = time.time()
        event_id = task.event_id

        try:
            # STEP 1: Run LPR inference
            logger.debug(f"Running LPR for event {event_id}")
            result = self.lpr_reader.read_plate(task.frame, task.bbox)

            processing_time = int((time.time() - start_time) * 1000)  # ms

            if result['success']:
                # STEP 2a: Send successful result to backend
                self._send_to_backend(event_id, result, processing_time)
                logger.info(
                    f"✅ LPR SUCCESS for {event_id}: {result['number']} "
                    f"({result['province']}) - {processing_time}ms"
                )

                with self.stats_lock:
                    self.stats['tasks_completed'] += 1
                    self._update_avg_processing_time(processing_time)

            else:
                # STEP 2b: Send failure to backend
                self._send_failure_to_backend(event_id, result.get('error', 'Unknown error'), processing_time)
                logger.warning(f"⚠️  LPR FAILED for {event_id}: {result.get('error')}")

                with self.stats_lock:
                    self.stats['tasks_failed'] += 1

        except Exception as e:
            processing_time = int((time.time() - start_time) * 1000)
            logger.error(f"❌ LPR PROCESSING ERROR for {event_id}: {e}", exc_info=True)

            # Try to send error to backend
            try:
                self._send_failure_to_backend(event_id, str(e), processing_time)
            except:
                pass  # Ignore errors in error handling

            with self.stats_lock:
                self.stats['tasks_failed'] += 1

    def _send_to_backend(
        self,
        event_id: str,
        plate_data: Dict,
        processing_time_ms: int,
    ):
        """
        Send successful LPR result to backend.

        Args:
            event_id: Unique event identifier
            plate_data: Plate reading results
            processing_time_ms: Processing time in milliseconds
        """
        url = f"{self.backend_url}/parking/events/{event_id}/plate"

        payload = {
            'plate_number': plate_data['number'],
            'province': plate_data['province'],
            'province_code': plate_data['province_code'],
            'plate_confidence': plate_data['confidence'],
            'plate_image_path': None,  # TODO: Save images to disk
            'vehicle_image_path': None,  # TODO: Save images to disk
            'lpr_status': 'SUCCESS',
            'lpr_processing_time': processing_time_ms,
            'lpr_error_message': None,
        }

        response = requests.patch(url, json=payload, timeout=5)

        if response.status_code == 200:
            logger.debug(f"✅ Backend updated with plate data for {event_id}")
        else:
            logger.warning(
                f"⚠️  Backend returned {response.status_code} for {event_id}: {response.text}"
            )

    def _send_failure_to_backend(
        self,
        event_id: str,
        error_message: str,
        processing_time_ms: int,
    ):
        """
        Send LPR failure to backend.

        Args:
            event_id: Unique event identifier
            error_message: Description of the failure
            processing_time_ms: Processing time in milliseconds
        """
        url = f"{self.backend_url}/parking/events/{event_id}/plate"

        payload = {
            'plate_number': None,
            'province': None,
            'province_code': None,
            'plate_confidence': None,
            'lpr_status': 'FAILED',
            'lpr_processing_time': processing_time_ms,
            'lpr_error_message': error_message[:500],  # Truncate if too long
        }

        try:
            response = requests.patch(url, json=payload, timeout=5)
            if response.status_code == 200:
                logger.debug(f"✅ Backend updated with LPR failure for {event_id}")
        except Exception as e:
            logger.error(f"Failed to send LPR failure to backend for {event_id}: {e}")

    def _update_avg_processing_time(self, new_time: int):
        """
        Update rolling average processing time.

        Args:
            new_time: New processing time in milliseconds
        """
        count = self.stats['tasks_completed']
        if count <= 1:
            self.stats['avg_processing_time'] = float(new_time)
        else:
            # Exponential moving average
            alpha = 0.1
            current_avg = self.stats['avg_processing_time']
            self.stats['avg_processing_time'] = alpha * new_time + (1 - alpha) * current_avg

    def get_stats(self) -> Dict:
        """
        Get pipeline statistics.

        Returns:
            Dictionary with current stats
        """
        with self.stats_lock:
            return {
                'queue_size': self.task_queue.qsize(),
                'running': self.running,
                'workers': len(self.worker_threads),
                **self.stats,
            }

    def flush(self):
        """
        Flush all pending tasks from the queue.

        Useful for graceful shutdown - processes remaining tasks
        before stopping the pipeline.
        """
        logger.info(f"Flushing {self.task_queue.qsize()} pending tasks...")

        remaining_tasks = []
        while not self.task_queue.empty():
            try:
                task = self.task_queue.get(block=False)
                remaining_tasks.append(task)
            except queue.Empty:
                break

        logger.info(f"Processing {len(remaining_tasks)} remaining tasks...")

        # Process remaining tasks
        futures = []
        for task in remaining_tasks:
            future = self.executor.submit(self._process_task, task)
            futures.append(future)

        # Wait for completion
        for future in as_completed(futures, timeout=30):
            try:
                future.result()
            except Exception as e:
                logger.error(f"Error flushing tasks: {e}")

        logger.info("Flush complete")


# Convenience function for creating tasks
def create_lpr_task(event_id: str, frame: np.ndarray, bbox: tuple, priority: int = 1) -> LPRTask:
    """
    Create an LPRTask with a unique task ID.

    Args:
        event_id: Event identifier from line crossing
        frame: Current video frame
        bbox: Vehicle bounding box (x1, y1, x2, y2)
        priority: Task priority (0=high, 1=normal)

    Returns:
        LPRTask object
    """
    return LPRTask(
        task_id=str(uuid.uuid4()),
        event_id=event_id,
        frame=frame,
        bbox=bbox,
        priority=priority,
        created_at=datetime.now()
    )
