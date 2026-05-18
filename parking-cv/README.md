# 🚗 Smart Parking System - Edge AI Detection

Python-based edge AI script for detecting cars crossing virtual lines using YOLOv8 and OpenCV.

## Features

- ✅ **YOLOv8 Object Detection** - State-of-the-art vehicle detection
- ✅ **Virtual Line Crossing** - Detect cars entering/exiting
- ✅ **Direction Detection** - Top-to-bottom (IN) vs Bottom-to-top (OUT)
- ✅ **Fault Tolerant** - Event buffer with retry logic
- ✅ **Crash Recovery** - Automatic buffer persistence on shutdown
- ✅ **Background Sync** - Non-blocking HTTP requests to backend
- ✅ **Idempotency** - UUID-based event tracking

## Prerequisites

- Python 3.8+
- Webcam or video file
- Backend API running on `http://localhost:3000`

## Installation

### 1. Create Virtual Environment

```bash
python -m venv venv

# Windows
venv\Scripts\activate

# Linux/Mac
source venv/bin/activate
```

### 2. Install Dependencies

```bash
pip install -r requirements.txt
```

### 3. Configure Settings

Edit `config.json` to match your setup:

```json
{
  "backend_url": "http://localhost:3000/api/parking/event",
  "video_source": 0,              // 0 for webcam, or path to video file
  "line_y_position": 300,         // Y-coordinate of detection line
  "model_name": "yolov8n.pt",     // YOLOv8 model (nano is fastest)
  "confidence_threshold": 0.5,    // Detection confidence threshold
  "retry_interval_seconds": 2,    // Retry interval for failed requests
  "request_timeout_seconds": 5    // HTTP request timeout
}
```

## Usage

### Basic Usage

```bash
python main.py
```

### Press 'q' to quit

The detection window will open showing:
- Real-time object detection
- Virtual detection line (yellow)
- Frame counter
- Buffer size (pending events)

## How It Works

### 1. Object Detection

```
Video Stream → YOLOv8 → Vehicle Detections → Bounding Boxes
```

### 2. Line Crossing Detection

```
For each frame:
  1. Calculate centroid of each vehicle bbox
  2. Track position relative to virtual line
  3. Detect crossing direction:
     - Above → Below line = IN (car entering)
     - Below → Above line = OUT (car exiting)
```

### 3. Event Flow

```
Line Cross → Generate UUID → Add to Buffer → Background Thread → HTTP POST
                                                           ↓
                                                   Success (200) → Remove
                                                   Duplicate (409) → Remove
                                                   Failure → Keep in Buffer
```

## Fault Tolerance Features

### 1. Event Buffer

**Problem:** What if network drops when a car crosses?

**Solution:**
```python
# Event is added to in-memory buffer
event_buffer.add_event({
    'event_id': uuid.uuid4(),
    'event': 'IN',
    'timestamp': datetime.now().isoformat()
})

# Background thread retries until successful
```

### 2. Crash Recovery

**Problem:** What if script crashes with unsent events?

**Solution:**
```python
# On shutdown/crash, buffer is saved to disk
atexit.register(event_buffer.save_to_disk)

# On restart, buffer is automatically loaded
event_buffer._load_from_disk()
```

### 3. Idempotency

**Problem:** What if duplicate events are sent?

**Solution:**
- Each event has a unique UUID
- Backend checks for duplicate `event_id`
- Returns 409 Conflict for duplicates
- Event is safely removed from buffer

## Configuration Options

### Video Source

```json
"video_source": 0              // Webcam (default camera)
"video_source": "test.mp4"     // Video file
"video_source": "rtsp://..."   // IP camera stream
```

### Detection Line Position

The `line_y_position` is the Y-coordinate (in pixels) where the virtual line is drawn.

- **Lower value** (e.g., 200): Line closer to top
- **Higher value** (e.g., 400): Line closer to bottom

**Tip:** Position the line where cars are clearly visible and not occluded.

### Model Selection

```json
"model_name": "yolov8n.pt"     // Nano - Fastest, good for real-time
"model_name": "yolov8s.pt"     // Small - Slightly more accurate
"model_name": "yolov8m.pt"     // Medium - Better accuracy, slower
```

For real-time detection on edge devices, use **yolov8n.pt** (nano).

## Vehicle Classes Detected

- Car
- Motorcycle
- Bus
- Truck

## API Integration

The script sends POST requests to:

```
POST http://localhost:3000/api/parking/event
Content-Type: application/json

{
  "event_id": "550e8400-e29b-41d4-a716-446655440000",
  "event": "IN",
  "timestamp": "2024-03-09T10:30:00.000Z",
  "confidence": 0.95
}
```

## Troubleshooting

### No detections

- Lower `confidence_threshold` in `config.json`
- Ensure adequate lighting
- Check if vehicles are in frame

### False detections

- Increase `confidence_threshold`
- Adjust `line_y_position` to avoid edge areas
- Ensure camera angle is not too steep

### Events not reaching backend

- Check backend is running: `curl http://localhost:3000/health`
- Check `backend_url` in `config.json`
- Check buffer size in detection window
- Review console logs for error messages

### High latency

- Use lighter model: `yolov8n.pt`
- Reduce video resolution
- Use GPU if available (CUDA)

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    main.py                              │
├─────────────────────────────────────────────────────────┤
│                                                           │
│  ┌─────────────┐    ┌──────────────┐    ┌────────────┐ │
│  │  Video      │───→│  YOLOv8      │───→│  Line      │ │
│  │  Capture    │    │  Detection   │    │  Crossing  │ │
│  └─────────────┘    └──────────────┘    └────────────┘ │
│                                                     │     │
│                                                     ▼     │
│                                              ┌──────────┐ │
│                                              │   UUID   │ │
│                                              │ Generator│ │
│                                              └──────────┘ │
│                                                     │     │
│                                                     ▼     │
│                                              ┌──────────┐ │
│                                              │   Event  │ │
│                                              │  Buffer  │ │
│                                              └──────────┘ │
│                                                     │     │
│                     ┌───────────────────────────────┘     │
│                     │                                     │
│                     ▼                                     │
│           ┌─────────────────────┐                         │
│           │  Background Thread  │                         │
│           │  (Event Sender)     │                         │
│           └─────────────────────┘                         │
│                     │                                     │
│                     ▼                                     │
│           ┌─────────────────────┐                         │
│           │  HTTP POST          │                         │
│           │  Backend API        │                         │
│           └─────────────────────┘                         │
│                                                           │
└───────────────────────────────────────────────────────────┘
```

## Performance

### Expected Performance (yolov8n.pt)

| Hardware | Resolution | FPS |
|----------|-----------|-----|
| CPU (Modern) | 640x480 | 15-20 |
| CPU (Older) | 640x480 | 5-10 |
| GPU (GTX 1650) | 640x480 | 60+ |
| GPU (RTX 3060) | 640x480 | 120+ |

## Development

### Running Tests

```bash
# Test with video file
python main.py

# Test with webcam
# Edit config.json: "video_source": 0
python main.py
```

### Debug Mode

Add print statements to track detections:
```python
print(f"[DEBUG] Detected {len(detections)} objects")
print(f"[DEBUG] Crossing events: {crossing_events}")
```

## License

MIT

## Contributing

This is part of a Bachelor's degree final project.
