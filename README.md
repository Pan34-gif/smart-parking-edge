# Smart Parking System - Edge Devices

Edge-side components for the Smart Parking Status Display System. These run on local hardware (PC + ESP32 microcontrollers) and communicate with the cloud backend via HTTP REST API and local MQTT.

## Components

| Folder | Description | Hardware |
|--------|-------------|----------|
| `parking-cv/` | Python edge agent — YOLOv8 vehicle detection, event reporting, LAN camera discovery | PC (Windows/Linux) |
| `esp32-camera/` | MJPEG streaming firmware — serves live video feed over HTTP | ESP32-WROVER-DEV + OV2640 |
| `esp32-display/` | LED display firmware — shows available parking count via MQTT | NodeMCU-32S + MAX7219 LED matrix |

## Architecture

```
[ESP32-CAM] --MJPEG--> [PC: parking-cv] --HTTP--> [Cloud: parking-service]
                              |
                         local MQTT
                              |
                        [ESP32-Display]
```

## Quick Start

### 1. Edge Agent (parking-cv)

```bash
cd parking-cv
python -m venv venv
.\venv\Scripts\Activate.ps1   # Windows
pip install -r requirements.txt
```

Edit `config.json` with your backend URL and agent token, then:

```bash
python run_agent.py
```

### 2. ESP32 Firmware (PlatformIO)

Open each firmware folder in VS Code with the PlatformIO extension. Update WiFi credentials in `src/main.cpp`, then click Upload.

## Related Repositories

- [smart-parking-service](https://github.com/Pan34-gif/smart-parking-service) — NestJS backend API
- [smart-parking-web](https://github.com/Pan34-gif/smart-parking-web) — Vue.js frontend
