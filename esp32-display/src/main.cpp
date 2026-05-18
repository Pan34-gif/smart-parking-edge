#include <Arduino.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <MD_Parola.h>
#include <MD_MAX72xx.h>
#include <SPI.h>

// ==========================================
// ตั้งค่าฮาร์ดแวร์ป้ายไฟ
// ==========================================
#define HARDWARE_TYPE MD_MAX72XX::FC16_HW
#define MAX_DEVICES 4
#define CS_PIN 5
MD_Parola myDisplay = MD_Parola(HARDWARE_TYPE, CS_PIN, MAX_DEVICES);

// ==========================================
// ตั้งค่า WiFi & MQTT
// ==========================================
const char* ssid = "<your-wifi-ssid>";
const char* password = "<your-wifi-password>";

// ใช้ mDNS hostname แทน hardcoded IP — ไม่ต้อง flash ใหม่เมื่อ IP เปลี่ยน
const char* mqtt_hostname = "<edge-pc-hostname>"; // PC hostname (resolve via mDNS → hostname.local)
const int mqtt_port = 1883;
IPAddress mqtt_server_ip;
const char* mqtt_user = "parking_user";
const char* mqtt_pass = "parking_pass";
const char* mqtt_topic = "parking/capacity";

// ==========================================
// ตั้งค่า Cloud Backend (Railway) สำหรับ HTTP Heartbeat
// ==========================================
const char* cloud_backend_url = "https://your-backend-url.up.railway.app/api/health/devices/esp32-display-01/heartbeat";
const char* device_id = "esp32-display-01";

WiFiClient espClient;
WiFiClientSecure secureClient;
PubSubClient client(espClient);

unsigned long lastHeartbeat = 0;

// ==========================================
// ฟังก์ชันรับข้อความจาก MQTT
// ==========================================
void callback(char* topic, byte* payload, unsigned int length) {
  Serial.print("Message arrived [");
  Serial.print(topic);
  Serial.print("] ");

  String messageTemp;
  for (unsigned int i = 0; i < length; i++) {
    messageTemp += (char)payload[i];
  }
  Serial.println(messageTemp);

  StaticJsonDocument<256> doc;
  DeserializationError error = deserializeJson(doc, payload, length);

  if (error) {
    Serial.print(F("deserializeJson() failed: "));
    Serial.println(error.f_str());
    return;
  }

  int current = doc["current"];
  int max_cap = doc["max"];
  int available = max_cap - current;

  static char displayString[20];
  if (current >= max_cap) {
    sprintf(displayString, "FULL");
  } else {
    sprintf(displayString, "P: %d", available);
  }

  myDisplay.displayClear();
  myDisplay.displayText(displayString, PA_CENTER, 0, 0, PA_PRINT, PA_NO_EFFECT);
}

// ==========================================
// ส่ง HTTP Heartbeat ไปยัง Cloud Backend (Railway)
// ==========================================
void sendCloudHeartbeat() {
  HTTPClient http;
  secureClient.setInsecure();

  http.begin(secureClient, cloud_backend_url);
  http.addHeader("Content-Type", "application/json");
  http.setTimeout(5000);

  int httpCode = http.POST("{}");

  if (httpCode == 200) {
    Serial.printf("[CLOUD] Heartbeat sent to Railway (HTTP %d)\n", httpCode);
  } else {
    Serial.printf("[CLOUD] Heartbeat failed (HTTP %d)\n", httpCode);
  }

  http.end();
}

// ==========================================
// ฟังก์ชันเชื่อมต่อ MQTT
// ==========================================
void reconnect() {
  while (!client.connected()) {
    Serial.print("Attempting MQTT connection...");
    String clientId = "parking-esp32-display-";
    clientId += String(random(0xffff), HEX);

    if (client.connect(clientId.c_str(), mqtt_user, mqtt_pass)) {
      Serial.println("connected!");
      client.subscribe(mqtt_topic, 1);

      myDisplay.displayClear();
      myDisplay.displayText("Ready!", PA_CENTER, 0, 0, PA_PRINT, PA_NO_EFFECT);
    } else {
      Serial.print("failed, rc=");
      Serial.print(client.state());
      Serial.println(" try again in 5 seconds");
      delay(5000);
    }
  }
}

void setup() {
  Serial.begin(115200);

  myDisplay.begin();
  myDisplay.setIntensity(0);
  myDisplay.displayClear();
  myDisplay.displayText("WIFI...", PA_CENTER, 0, 0, PA_PRINT, PA_NO_EFFECT);

  WiFi.begin(ssid, password);
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.println("\nWiFi connected");
  Serial.print("ESP32 IP: ");
  Serial.println(WiFi.localIP());

  // Resolve MQTT broker IP via mDNS (ไม่ต้อง hardcode IP อีกต่อไป)
  myDisplay.displayClear();
  myDisplay.displayText("DNS...", PA_CENTER, 0, 0, PA_PRINT, PA_NO_EFFECT);

  if (!MDNS.begin("esp32-display")) {
    Serial.println("[mDNS] Failed to start mDNS");
  }

  Serial.printf("[mDNS] Resolving %s.local ...\n", mqtt_hostname);
  int retries = 0;
  while (retries < 30) { // ลองสูงสุด 30 ครั้ง (15 วินาที)
    mqtt_server_ip = MDNS.queryHost(mqtt_hostname);
    if (mqtt_server_ip != IPAddress(0, 0, 0, 0)) {
      break;
    }
    Serial.print(".");
    delay(500);
    retries++;
  }

  if (mqtt_server_ip == IPAddress(0, 0, 0, 0)) {
    // Fallback: ถ้า mDNS ไม่ resolve ได้ ลองใช้ gateway IP (บาง hotspot gateway = PC)
    mqtt_server_ip = WiFi.gatewayIP();
    Serial.printf("[mDNS] Failed! Fallback to gateway: %s\n", mqtt_server_ip.toString().c_str());
  } else {
    Serial.printf("[mDNS] Resolved %s.local → %s\n", mqtt_hostname, mqtt_server_ip.toString().c_str());
  }

  myDisplay.displayClear();
  myDisplay.displayText("MQTT...", PA_CENTER, 0, 0, PA_PRINT, PA_NO_EFFECT);

  client.setServer(mqtt_server_ip, mqtt_port);
  client.setCallback(callback);
}

void loop() {
  if (!client.connected()) {
    reconnect();
  }
  client.loop();

  if (myDisplay.displayAnimate()) {
    myDisplay.displayReset();
  }

  if (millis() - lastHeartbeat > 30000) {
    client.publish("parking/heartbeat/esp32-display-01", "{\"status\":\"alive\"}", true);
    Serial.println("[MQTT] Heartbeat sent to local broker");

    sendCloudHeartbeat();

    lastHeartbeat = millis();
  }
}
