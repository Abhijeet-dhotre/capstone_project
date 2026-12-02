/*
 * SafeToy v10 Production Firmware (XIAO ESP32-S3)
 * - Uses FluxGarage_RoboEyes.h for OLED eye animations
 * - Auto hard-resets saved Wi-Fi credentials whenever new firmware is flashed
 * - Option A Wi-Fi: Auto-connects to saved Wi-Fi on normal reboots; falls back
 *   to SafeToy hotspot if unavailable at boot (15s) or if Wi-Fi drops for 20s
 * - Hold Touch Pad for 10s during boot to factory-reset saved Wi-Fi
 * - Authenticated per-device headers + HTTPS (Cloudflare Tunnel)
 * - Full-duplex PCM streaming + instant barge-in
 */

#include <driver/i2s.h>
#include <WiFiManager.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <Preferences.h>
#include <esp_task_wdt.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <FluxGarage_RoboEyes.h>

// ===================== PRODUCTION CONFIG =====================
#define USE_HTTPS 1

const char* SERVER_HOST = "safetoy.axrstore.me";
const int   SERVER_PORT = 443;

const char* DEVICE_ID    = "ST-F886B103";
const char* DEVICE_TOKEN = "UG_REwnjwovalqTB9jZkpOYtyySnWXjXaEDKrsXFE80";
// =============================================================

WiFiManager wifiManager;

#define OLED_SDA    3
#define OLED_SCL    6
#define OLED_WIDTH  128
#define OLED_HEIGHT 64

Adafruit_SSD1306 display(OLED_WIDTH, OLED_HEIGHT, &Wire, -1);
RoboEyes<Adafruit_SSD1306> eyes(display);

bool oledReady = false;
volatile bool isPlayingAudio = false;
volatile unsigned char currentMood = DEFAULT;
unsigned long disconnectStart = 0;

#define TOUCH_PIN 2
#define LED_PIN   21

#define MIC_I2S_WS  4
#define MIC_I2S_SCK 5
#define MIC_I2S_SD  1

#define AMP_I2S_LRC  7
#define AMP_I2S_BCLK 8
#define AMP_I2S_DIN  9
#define AMP_ENABLE   44

#define SAMPLE_RATE     24000
#define MIC_SAMPLE_RATE 16000

#define MIC_I2S_PORT  I2S_NUM_0
#define AMP_I2S_PORT  I2S_NUM_1

void resetWifiOnNewFlash() {
  Preferences prefs;
  prefs.begin("safetoy_meta", false);
  String currentBuild = String(__DATE__) + " " + String(__TIME__);
  String lastBuild = prefs.getString("build_id", "");

  if (currentBuild != lastBuild) {
    Serial.println("New firmware flashed — hard-resetting saved Wi-Fi credentials!");
    wifiManager.resetSettings();
    WiFi.disconnect(true, true);
    prefs.putString("build_id", currentBuild);
  }
  prefs.end();
}

void checkBootWifiReset() {
  if (digitalRead(TOUCH_PIN) == HIGH) {
    Serial.println("Touch held at boot — hold 10s to factory-reset Wi-Fi...");
    unsigned long start = millis();
    while (digitalRead(TOUCH_PIN) == HIGH) {
      if (millis() - start >= 10000) {
        Serial.println("Resetting Wi-Fi credentials!");
        wifiManager.resetSettings();
        WiFi.disconnect(true, true);
        delay(500);
        ESP.restart();
      }
      delay(50);
    }
  }
}

void animationTask(void* parameter) {
  while (true) {
    if (oledReady) {
      eyes.setMood(isPlayingAudio ? HAPPY : currentMood);
      eyes.update();
    }
    delay(20);
  }
}

void setup() {
  Serial.begin(115200);
  delay(800);

  pinMode(TOUCH_PIN, INPUT);
  pinMode(LED_PIN, OUTPUT);
  pinMode(AMP_ENABLE, OUTPUT);
  digitalWrite(AMP_ENABLE, LOW);
  digitalWrite(LED_PIN, HIGH); // Active-LOW on XIAO ESP32-S3

  resetWifiOnNewFlash();
  checkBootWifiReset();

  // Initialize OLED first so eyes animate during Wi-Fi setup
  Wire.begin(OLED_SDA, OLED_SCL);
  if (display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    oledReady = true;
    eyes.begin(OLED_WIDTH, OLED_HEIGHT, 50);
    eyes.setAutoblinker(true, 3, 2);
    eyes.setMood(DEFAULT);
    eyes.update();
    xTaskCreatePinnedToCore(animationTask, "anim", 4096, NULL, 1, NULL, 1);
    Serial.println("OLED RoboEyes started!");
  } else {
    Serial.println("OLED init failed! Check OLED_SDA / OLED_SCL pins.");
  }

  connectToWiFi();
  setupMicrophoneI2S();
  setupSpeakerI2S(SAMPLE_RATE);

  // Enable 30-second hardware watchdog AFTER Wi-Fi setup completes
  esp_task_wdt_config_t wdt_cfg = {
    .timeout_ms = 30000,
    .idle_core_mask = 0,
    .trigger_panic = true
  };
  esp_task_wdt_reconfigure(&wdt_cfg);
  esp_task_wdt_add(NULL);

  Serial.println("SafeToy v10 Ready. Touch and HOLD to talk.");
}

void loop() {
  esp_task_wdt_reset();

  if (WiFi.status() != WL_CONNECTED) {
    if (disconnectStart == 0) disconnectStart = millis();
    WiFi.reconnect();
    if (millis() - disconnectStart > 20000) {
      Serial.println("Wi-Fi lost for 20s — restarting into setup hotspot...");
      ESP.restart();
    }
    delay(1000);
    return;
  } else {
    disconnectStart = 0;
  }

  if (digitalRead(TOUCH_PIN) == HIGH) {
    delay(40);
    if (digitalRead(TOUCH_PIN) == HIGH) {
      while (streamTalkTurn()) {
        esp_task_wdt_reset();
        Serial.println("Barge-in -> next turn...");
      }
    }
  }
  delay(10);
}

void connectToWiFi() {
  WiFi.mode(WIFI_STA);
  wifiManager.setConnectTimeout(15);       // Try saved Wi-Fi for 15s
  wifiManager.setConfigPortalTimeout(180); // Keep fallback hotspot open for 3 min
  String apName = String("SafeToy-") + String(DEVICE_ID);

  // Tries saved Wi-Fi first; automatically broadcasts apName if it fails
  if (!wifiManager.autoConnect(apName.c_str())) {
    Serial.println("Wi-Fi setup timed out, restarting...");
    delay(1000);
    ESP.restart();
  }

  Serial.print("Connected! IP: ");
  Serial.println(WiFi.localIP());
}

void setupMicrophoneI2S() {
  i2s_config_t i2s_config = {
    .mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX),
    .sample_rate = MIC_SAMPLE_RATE,
    .bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT,
    .channel_format = I2S_CHANNEL_FMT_ONLY_LEFT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count = 8,
    .dma_buf_len = 256,
    .use_apll = false,
    .tx_desc_auto_clear = false,
    .fixed_mclk = 0
  };
  i2s_pin_config_t pin_config = {
    .bck_io_num = MIC_I2S_SCK,
    .ws_io_num = MIC_I2S_WS,
    .data_out_num = I2S_PIN_NO_CHANGE,
    .data_in_num = MIC_I2S_SD
  };
  i2s_driver_install(MIC_I2S_PORT, &i2s_config, 0, NULL);
  i2s_set_pin(MIC_I2S_PORT, &pin_config);
  i2s_zero_dma_buffer(MIC_I2S_PORT);
}

void setupSpeakerI2S(int rate) {
  i2s_config_t i2s_config = {
    .mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX),
    .sample_rate = (uint32_t)rate,
    .bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT,
    .channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count = 8,
    .dma_buf_len = 256,
    .use_apll = false,
    .tx_desc_auto_clear = true,
    .fixed_mclk = 0
  };
  i2s_pin_config_t pin_config = {
    .bck_io_num = AMP_I2S_BCLK,
    .ws_io_num = AMP_I2S_LRC,
    .data_out_num = AMP_I2S_DIN,
    .data_in_num = I2S_PIN_NO_CHANGE
  };
  static bool installed = false;
  if (!installed) {
    i2s_driver_install(AMP_I2S_PORT, &i2s_config, 0, NULL);
    i2s_set_pin(AMP_I2S_PORT, &pin_config);
    installed = true;
  } else {
    i2s_set_sample_rates(AMP_I2S_PORT, (uint32_t)rate);
  }
  i2s_zero_dma_buffer(AMP_I2S_PORT);
}

void playPcmChunk(uint8_t* data, int len, uint8_t &leftoverByte, bool &hasLeftover, long &totalWritten) {
  static uint8_t aligned[514];
  static int16_t stereo[514];

  int offset = hasLeftover ? 1 : 0;
  if (hasLeftover) {
    aligned[0] = leftoverByte;
    hasLeftover = false;
  }
  memcpy(aligned + offset, data, len);
  int totalBytes = len + offset;

  if (totalBytes % 2 != 0) {
    leftoverByte = aligned[totalBytes - 1];
    hasLeftover = true;
    totalBytes--;
  }
  if (totalBytes > 0) {
    int samples = totalBytes / 2;
    int16_t* mono = (int16_t*)aligned;
    for (int i = 0; i < samples; i++) {
      stereo[i * 2] = mono[i];
      stereo[i * 2 + 1] = mono[i];
    }
    size_t written = 0;
    i2s_write(AMP_I2S_PORT, stereo, samples * 4, &written, portMAX_DELAY);
    totalWritten += written;
  }
}

bool streamTalkTurn() {
#if USE_HTTPS
  WiFiClientSecure client;
  client.setInsecure();
#else
  WiFiClient client;
#endif

  if (!client.connect(SERVER_HOST, SERVER_PORT)) {
    Serial.println("Connection failed — check server & Wi-Fi.");
    return false;
  }
  client.setTimeout(30000);

  client.println("POST /upload_stream_pcm HTTP/1.1");
  client.print("Host: "); client.println(SERVER_HOST);
  client.print("X-Device-ID: "); client.println(DEVICE_ID);
  client.print("X-Device-Token: "); client.println(DEVICE_TOKEN);
  client.println("Content-Type: application/octet-stream");
  client.println("Transfer-Encoding: chunked");
  client.println("Connection: close");
  client.println();

  digitalWrite(LED_PIN, LOW); // LED ON
  i2s_zero_dma_buffer(MIC_I2S_PORT);

  uint8_t micBuf[1024];
  unsigned long releaseStart = 0;

  while (client.connected()) {
    esp_task_wdt_reset();
    if (digitalRead(TOUCH_PIN) == LOW) {
      if (releaseStart == 0) releaseStart = millis();
      if (millis() - releaseStart > 80) break;
    } else {
      releaseStart = 0;
    }

    size_t bytesRead = 0;
    i2s_read(MIC_I2S_PORT, micBuf, sizeof(micBuf), &bytesRead, portMAX_DELAY);
    if (bytesRead > 0) {
      client.printf("%x\r\n", (unsigned int)bytesRead);
      client.write(micBuf, bytesRead);
      client.print("\r\n");
    }
  }

  client.print("0\r\n\r\n");
  digitalWrite(LED_PIN, HIGH); // LED OFF

  bool headersDone = false, isChunked = false, interrupted = false;
  int statusCode = 0;

  while (client.connected() || client.available()) {
    esp_task_wdt_reset();
    if (digitalRead(TOUCH_PIN) == HIGH) { interrupted = true; break; }
    if (!client.available()) { delay(5); continue; }

    String line = client.readStringUntil('\n');
    if (line.startsWith("HTTP/")) {
      int sp = line.indexOf(' ');
      if (sp > 0) statusCode = line.substring(sp + 1, sp + 4).toInt();
    } else if (line.startsWith("X-Emotion:")) {
      String em = line.substring(10); em.trim();
      if (em == "happy" || em == "excited") currentMood = HAPPY;
      else if (em == "sad") currentMood = TIRED;
      else if (em == "angry") currentMood = ANGRY;
      else currentMood = DEFAULT;
    } else if (line.indexOf("chunked") != -1) {
      isChunked = true;
    }
    if (line == "\r") { headersDone = true; break; }
    if (line.length() == 0) break;
  }

  if (interrupted) { client.stop(); return true; }
  if (!headersDone || statusCode != 200) {
    Serial.printf("HTTP %d\n", statusCode);
    client.stop();
    return false;
  }

  isPlayingAudio = true;
  digitalWrite(AMP_ENABLE, HIGH);
  delay(10);
  setupSpeakerI2S(SAMPLE_RATE);

  uint8_t buff[512];
  uint8_t leftoverByte = 0;
  bool hasLeftover = false;
  long totalWritten = 0;
  unsigned long lastData = millis();

  if (isChunked) {
    while ((client.connected() || client.available()) && !interrupted) {
      esp_task_wdt_reset();
      if (digitalRead(TOUCH_PIN) == HIGH) { interrupted = true; break; }
      if (!client.available()) {
        if (millis() - lastData > 15000) break;
        delay(2);
        continue;
      }
      String lenLine = client.readStringUntil('\n');
      lenLine.trim();
      if (lenLine.length() == 0) continue;
      int chunkLen = (int)strtol(lenLine.c_str(), NULL, 16);
      if (chunkLen <= 0) break;

      int remaining = chunkLen;
      while (remaining > 0 && (client.connected() || client.available())) {
        esp_task_wdt_reset();
        if (digitalRead(TOUCH_PIN) == HIGH) { interrupted = true; break; }
        int avail = client.available();
        if (avail > 0) {
          lastData = millis();
          int toRead = min((int)sizeof(buff), min(remaining, avail));
          int n = client.read(buff, toRead);
          if (n > 0) {
            remaining -= n;
            playPcmChunk(buff, n, leftoverByte, hasLeftover, totalWritten);
          }
        } else {
          if (millis() - lastData > 15000) { remaining = 0; break; }
          delay(2);
        }
      }
    }
  } else {
    while (client.connected() || client.available()) {
      esp_task_wdt_reset();
      if (digitalRead(TOUCH_PIN) == HIGH) { interrupted = true; break; }
      int avail = client.available();
      if (avail > 0) {
        int n = client.read(buff, min((int)sizeof(buff), avail));
        if (n > 0) playPcmChunk(buff, n, leftoverByte, hasLeftover, totalWritten);
      } else {
        if (millis() - lastData > 15000) break;
        delay(2);
      }
    }
  }

  client.stop();
  i2s_zero_dma_buffer(AMP_I2S_PORT);
  digitalWrite(AMP_ENABLE, LOW);
  isPlayingAudio = false;
  return interrupted;
}