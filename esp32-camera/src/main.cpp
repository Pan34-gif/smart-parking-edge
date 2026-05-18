#include "esp_camera.h"
#include <WiFi.h>
#include <ESPmDNS.h>
#include "esp_http_server.h"
#include <lwip/sockets.h>

// ==========================================
// 📍 ตั้งค่า WiFi - Station Mode (ต่อเข้า Hotspot มือถือ)
// ESP32 + PC ต่อ Hotspot เดียวกัน → สัญญาณดีกว่า SoftAP มาก
// ==========================================
const char* wifi_ssid = "<your-wifi-ssid>";
const char* wifi_password = "<your-wifi-password>";

// ==========================================
// 📍 ขาพินของบอร์ด ESP32-WROVER-DEV + OV2640
// ==========================================
#define PWDN_GPIO_NUM     -1
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM     21
#define SIOD_GPIO_NUM     26
#define SIOC_GPIO_NUM     27
#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       19
#define Y4_GPIO_NUM       18
#define Y3_GPIO_NUM        5
#define Y2_GPIO_NUM        4
#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22

httpd_handle_t stream_httpd = NULL;

#define BOUNDARY "frame"
static const char* STREAM_CONTENT_TYPE = "multipart/x-mixed-replace;boundary=" BOUNDARY;
static const char* STREAM_PART = "\r\n--" BOUNDARY "\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n";

// Performance tracking
#define DIAG_INTERVAL 30  // รายงานทุก 30 frames

static esp_err_t stream_handler(httpd_req_t *req) {
  camera_fb_t *fb = NULL;
  esp_err_t res = ESP_OK;
  char part_header[64];

  res = httpd_resp_set_type(req, STREAM_CONTENT_TYPE);
  if (res != ESP_OK) return res;

  int sockfd = httpd_req_to_sockfd(req);
  int yes = 1;
  setsockopt(sockfd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes));

  // Diagnostic counters
  uint32_t frameCount = 0;
  uint32_t totalCaptureMs = 0;
  uint32_t totalSendMs = 0;
  uint32_t totalBytes = 0;
  uint32_t minFrameSize = UINT32_MAX;
  uint32_t maxFrameSize = 0;
  uint32_t intervalStartMs = millis();

  Serial.println("========================================");
  Serial.println("  STREAM DIAGNOSTICS STARTED");
  Serial.printf("  Mode: Station | Resolution: VGA | Quality: 14 | Buffers: 3\n");
  Serial.printf("  WiFi RSSI: %d dBm\n", WiFi.RSSI());
  Serial.println("========================================");

  while (true) {
    // วัดเวลา capture
    uint32_t captureStart = millis();
    fb = esp_camera_fb_get();
    uint32_t captureMs = millis() - captureStart;

    if (!fb) {
      Serial.println("[DIAG] Camera capture FAILED!");
      res = ESP_FAIL;
      break;
    }

    // วัดเวลา send
    uint32_t sendStart = millis();

    size_t hlen = snprintf(part_header, sizeof(part_header), STREAM_PART, fb->len);
    res = httpd_resp_send_chunk(req, part_header, hlen);

    if (res == ESP_OK) {
      res = httpd_resp_send_chunk(req, (const char *)fb->buf, fb->len);
    }

    uint32_t sendMs = millis() - sendStart;

    // สะสมสถิติ
    totalCaptureMs += captureMs;
    totalSendMs += sendMs;
    totalBytes += fb->len;
    if (fb->len < minFrameSize) minFrameSize = fb->len;
    if (fb->len > maxFrameSize) maxFrameSize = fb->len;
    frameCount++;

    esp_camera_fb_return(fb);
    if (res != ESP_OK) break;

    // รายงานทุก DIAG_INTERVAL frames
    if (frameCount % DIAG_INTERVAL == 0) {
      uint32_t elapsedMs = millis() - intervalStartMs;
      float fps = (elapsedMs > 0) ? (DIAG_INTERVAL * 1000.0f / elapsedMs) : 0;
      float avgCapture = (float)totalCaptureMs / DIAG_INTERVAL;
      float avgSend = (float)totalSendMs / DIAG_INTERVAL;
      float avgSize = (float)totalBytes / DIAG_INTERVAL / 1024.0f;
      float throughput = (elapsedMs > 0) ? (totalBytes * 8.0f / elapsedMs / 1000.0f) : 0; // Mbps

      Serial.println("----------------------------------------");
      Serial.printf("[DIAG] Frames: %u | FPS: %.1f\n", frameCount, fps);
      Serial.printf("[DIAG] Capture: %.0fms avg | Send: %.0fms avg | Total: %.0fms/frame\n",
        avgCapture, avgSend, avgCapture + avgSend);
      Serial.printf("[DIAG] Frame size: %.1fKB avg | min: %.1fKB | max: %.1fKB\n",
        avgSize, minFrameSize / 1024.0f, maxFrameSize / 1024.0f);
      Serial.printf("[DIAG] Throughput: %.2f Mbps\n", throughput);
      Serial.printf("[DIAG] WiFi RSSI: %d dBm | Free heap: %uKB | PSRAM free: %uKB\n",
        WiFi.RSSI(),
        ESP.getFreeHeap() / 1024,
        ESP.getFreePsram() / 1024);

      // Bottleneck analysis
      if (fps < 5) {
        Serial.println("[DIAG] ⚠ CRITICAL: FPS < 5 - stream unusable");
      } else if (fps < 10) {
        Serial.println("[DIAG] ⚠ WARNING: FPS < 10 - noticeable lag");
      } else if (fps < 15) {
        Serial.println("[DIAG] ○ ACCEPTABLE: FPS 10-15");
      } else {
        Serial.println("[DIAG] ✓ GOOD: FPS 15+");
      }

      if (avgCapture > avgSend * 2) {
        Serial.println("[DIAG] → Bottleneck: CAMERA (capture too slow)");
      } else if (avgSend > avgCapture * 2) {
        Serial.println("[DIAG] → Bottleneck: NETWORK (send too slow)");
      } else {
        Serial.println("[DIAG] → Bottleneck: BALANCED (both similar)");
      }

      // Reset counters
      totalCaptureMs = 0;
      totalSendMs = 0;
      totalBytes = 0;
      minFrameSize = UINT32_MAX;
      maxFrameSize = 0;
      intervalStartMs = millis();
    }
  }

  Serial.printf("[DIAG] Stream ended after %u frames\n", frameCount);
  return res;
}

void startCameraServer() {
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.server_port = 81;

  httpd_uri_t stream_uri = {
    .uri       = "/stream",
    .method    = HTTP_GET,
    .handler   = stream_handler,
    .user_ctx  = NULL
  };

  if (httpd_start(&stream_httpd, &config) == ESP_OK) {
    httpd_register_uri_handler(stream_httpd, &stream_uri);
  }
}

void setup() {
  Serial.begin(115200);
  Serial.setDebugOutput(false);
  Serial.println();

  // ⚙️ ตั้งค่ากล้อง
  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sscb_sda = SIOD_GPIO_NUM;
  config.pin_sscb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_JPEG;
  config.grab_mode = CAMERA_GRAB_LATEST;

  if(psramFound()){
    config.frame_size = FRAMESIZE_VGA;     // 640x480 — กลับใช้ VGA ได้เพราะ Hotspot เร็วกว่า SoftAP
    config.jpeg_quality = 10;              // คุณภาพสูงขึ้น (ค่าน้อย = quality ดี, bandwidth เพิ่ม)
    config.fb_count = 2;                   // 2 buffers — ลดจาก 3 เพราะ frame ใหญ่ขึ้น
    config.fb_location = CAMERA_FB_IN_PSRAM;
  } else {
    config.frame_size = FRAMESIZE_QVGA;
    config.jpeg_quality = 16;
    config.fb_count = 1;
    config.fb_location = CAMERA_FB_IN_DRAM;
  }

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("Camera init failed with error 0x%x", err);
    return;
  }

  // 🔧 Sensor tuning สำหรับ AI detection
  sensor_t * s = esp_camera_sensor_get();
  s->set_vflip(s, 0);
  s->set_hmirror(s, 0);
  // เพิ่มความคมชัดและ contrast เพื่อให้ YOLO แยก feature ได้ดีขึ้น
  s->set_sharpness(s, 2);    // เพิ่มความคม (range: -2 to 2)
  s->set_contrast(s, 1);     // เพิ่ม contrast เล็กน้อย (range: -2 to 2)
  s->set_brightness(s, 1);   // สว่างขึ้นเล็กน้อย (range: -2 to 2)
  s->set_saturation(s, 0);   // สีปกติ
  s->set_denoise(s, 1);      // ลด noise (auto)

  // 📶 Station Mode — ต่อเข้า Hotspot มือถือ
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(wifi_ssid, wifi_password);

  Serial.printf("Connecting to WiFi: %s", wifi_ssid);
  int retries = 0;
  while (WiFi.status() != WL_CONNECTED && retries < 30) {
    delay(500);
    Serial.print(".");
    retries++;
  }

  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("\nWiFi FAILED! Restarting...");
    ESP.restart();
  }

  Serial.println("\nWiFi connected!");
  Serial.printf("SSID: %s | RSSI: %d dBm\n", wifi_ssid, WiFi.RSSI());
  Serial.printf("Camera IP: %s\n", WiFi.localIP().toString().c_str());

  // ลงทะเบียน mDNS — parking-cv จะหากล้องด้วยชื่อ smartparking-cam.local
  if (MDNS.begin("smartparking-cam")) {
    MDNS.addService("http", "tcp", 81);
    Serial.println("[mDNS] Registered: smartparking-cam.local");
  }

  // เปิด Stream Server
  startCameraServer();

  Serial.println("==========================================");
  Serial.printf("Camera Ready! URL: http://%s:81/stream\n", WiFi.localIP().toString().c_str());
  Serial.println("  or: http://smartparking-cam.local:81/stream");
  Serial.println("==========================================");
}

void loop() {
  // ตรวจสอบ WiFi ถ้าหลุดให้ reconnect
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("[HEALTH] WiFi disconnected! Reconnecting...");
    WiFi.begin(wifi_ssid, wifi_password);
    int retries = 0;
    while (WiFi.status() != WL_CONNECTED && retries < 20) {
      delay(500);
      Serial.print(".");
      retries++;
    }
    if (WiFi.status() == WL_CONNECTED) {
      Serial.printf("\n[HEALTH] WiFi reconnected! IP: %s\n", WiFi.localIP().toString().c_str());
    } else {
      Serial.println("\n[HEALTH] Reconnect failed, restarting...");
      ESP.restart();
    }
  }

  // รายงาน system health ทุก 30 วินาที
  Serial.println("========== SYSTEM HEALTH ==========");
  Serial.printf("Uptime: %lus | Mode: Station | RSSI: %d dBm\n",
    millis() / 1000, WiFi.RSSI());
  Serial.printf("IP: %s\n", WiFi.localIP().toString().c_str());
  Serial.printf("Heap: %uKB free / %uKB total\n",
    ESP.getFreeHeap() / 1024, ESP.getHeapSize() / 1024);
  Serial.printf("PSRAM: %uKB free / %uKB total\n",
    ESP.getFreePsram() / 1024, ESP.getPsramSize() / 1024);
  Serial.println("====================================");
  delay(30000);
}
