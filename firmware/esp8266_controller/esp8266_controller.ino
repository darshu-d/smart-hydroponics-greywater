/*
  Smart hydroponic tower with greywater reuse - ESP8266 (NodeMCU) controller

  Reads pH, TDS, water temperature, air temperature/humidity, light, reservoir level,
  NFT flow and filtered-greywater turbidity; runs the same control rules as
  hydro/controller.py; drives 8 relays; publishes to MQTT and (optionally) ThingSpeak
  for the Jalvriksha app.

  Wiring (NodeMCU v3)
    I2C bus  D1=SCL, D2=SDA : LCD 20x4 (0x27), ADS1115 ADC (0x48), PCF8574 relay expander (0x20)
      ADS1115 A0 = pH module, A1 = TDS module, A2 = LDR divider, A3 = turbidity module
    D4 = DHT11 (air temperature, humidity)
    D3 = DS18B20 (water temperature, 4.7k pull-up)
    D5 = HC-SR04 TRIG, D6 = HC-SR04 ECHO (via 5V->3.3V divider)
    D7 = YF-S201 flow sensor (interrupt)
    PCF8574 P0..P7 -> 8-channel relay board (active LOW):
      P0 circulation pump, P1 greywater refill pump, P2 UV lamp, P3 mains top-up valve,
      P4 nutrient A+B dosing pump, P5 pH-down pump, P6 pH-up pump, P7 LED grow light

  Libraries: PubSubClient, ArduinoJson (v7), DHT sensor library, OneWire,
             DallasTemperature, Adafruit ADS1X15, LiquidCrystal_I2C, ThingSpeak
*/
#include <ESP8266WiFi.h>
#include <Wire.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <DHT.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <Adafruit_ADS1X15.h>
#include <LiquidCrystal_I2C.h>
#include <ThingSpeak.h>
#include <time.h>
#include "secrets.h"

// ---------------- pins and addresses ----------------
#define DHT_PIN      D4
#define ONEWIRE_PIN  D3
#define TRIG_PIN     D5
#define ECHO_PIN     D6
#define FLOW_PIN     D7
#define PCF8574_ADDR 0x20

enum Relay { CIRC = 0, REFILL, UV, FRESH, NUTRIENT, PH_DOWN, PH_UP, GROW_LIGHT };
const char* RELAY_NAMES[8] = {"circulation_pump", "refill_pump", "uv_lamp", "fresh_valve",
                              "nutrient_dose", "ph_down_dose", "ph_up_dose", "grow_light"};

// ---------------- calibration (set from your own buffer/standard readings) ----------------
// pH: two-point calibration. Measure the module voltage in pH 7.00 and pH 4.00 buffers.
float PH7_VOLTS = 2.50, PH4_VOLTS = 3.05;
// TDS: DFRobot-style polynomial with temperature compensation; K from a 707 ppm standard.
float TDS_K = 1.0;
// Ultrasonic: distance from the sensor to the reservoir floor, and to the full mark (cm).
const float TANK_EMPTY_CM = 30.0, TANK_FULL_CM = 4.0;
// Flow: YF-S201 gives about 7.5 Hz per L/min.
const float FLOW_HZ_PER_LPM = 7.5;
// Turbidity module: volts -> NTU (linear fit from two reference samples).
float NTU_PER_VOLT = -1200.0, NTU_OFFSET = 5000.0;

// ---------------- setpoints (lettuce by default; change over MQTT) ----------------
struct Setpoints { char crop[12]; float phLow, phHigh, tdsLow, tdsHigh; };
Setpoints sp = {"lettuce", 5.5, 6.5, 400, 600};
const Setpoints CROPS[] = {
  {"lettuce", 5.5, 6.5, 400, 600}, {"spinach", 6.0, 7.0, 900, 1150},
  {"basil", 5.5, 6.5, 500, 800},  {"tomato", 5.5, 6.5, 1000, 1750}};

const float REFILL_ON = 45, REFILL_OFF = 85, DRY_RUN = 15, HIGH_CUTOFF = 95;
const float MAX_NTU = 10, DEADBAND = 0.25, LUX_ON_BELOW = 8000;
const uint8_t LIGHT_ON_H = 6, LIGHT_OFF_H = 22;
const unsigned long MIX_WAIT_MS = 15UL * 60 * 1000;   // after any dose or top-up
const unsigned long DOSE_PULSE_MS = 4000;             // ~5 mL on a 75 mL/min peristaltic pump
const unsigned long PH_PULSE_MS = 800;                // ~1 mL
const unsigned long LOOP_MS = 5000, PUBLISH_MS = 10000, THINGSPEAK_MS = 20000;

// ---------------- objects and state ----------------
DHT dht(DHT_PIN, DHT11);
OneWire oneWire(ONEWIRE_PIN);
DallasTemperature waterProbe(&oneWire);
Adafruit_ADS1115 ads;
LiquidCrystal_I2C lcd(0x27, 20, 4);
WiFiClient netMqtt, netTs;
PubSubClient mqtt(netMqtt);

volatile unsigned long flowPulses = 0;
void IRAM_ATTR onFlowPulse() { flowPulses++; }

struct Reading { float ph, tds, waterT, airT, rh, lux, level, flow, ntu; };
Reading rd;
bool relay[8] = {false};
bool refilling = false, diluting = false, tdsDosing = false;
int8_t phMode = 0;                                    // -1 down, +1 up, 0 idle
unsigned long lastDoseMs = 0, phHoldUntil = 0, lastPhMs = 0, pulseEndMs = 0;
float lastPh = NAN;
float levelHist[5]; uint8_t levelCount = 0;
float levelOut[5];  uint8_t outCount = 0;
String alarms;

// ---------------- helpers ----------------
void writeRelays() {
  uint8_t bits = 0xFF;                                // active LOW board
  for (int i = 0; i < 8; i++) if (relay[i]) bits &= ~(1 << i);
  Wire.beginTransmission(PCF8574_ADDR);
  Wire.write(bits);
  Wire.endTransmission();
}

float median(float* v, uint8_t n) {
  float t[5]; for (uint8_t i = 0; i < n; i++) t[i] = v[i];
  for (uint8_t i = 1; i < n; i++) for (uint8_t j = i; j > 0 && t[j - 1] > t[j]; j--) { float x = t[j]; t[j] = t[j - 1]; t[j - 1] = x; }
  return n ? t[n / 2] : NAN;
}

void pushTo(float* buf, uint8_t& n, float v) {
  if (n < 5) { buf[n++] = v; return; }
  for (uint8_t i = 1; i < 5; i++) buf[i - 1] = buf[i];
  buf[4] = v;
}

float readLevelPct() {
  digitalWrite(TRIG_PIN, LOW); delayMicroseconds(2);
  digitalWrite(TRIG_PIN, HIGH); delayMicroseconds(10);
  digitalWrite(TRIG_PIN, LOW);
  unsigned long us = pulseIn(ECHO_PIN, HIGH, 30000UL);
  if (us == 0) return 0;                               // no echo reads as "empty" (a glitch)
  float cm = us * 0.0343 / 2;
  return constrain((TANK_EMPTY_CM - cm) / (TANK_EMPTY_CM - TANK_FULL_CM) * 100, 0, 100);
}

void readSensors() {
  waterProbe.requestTemperatures();
  rd.waterT = waterProbe.getTempCByIndex(0);
  if (rd.waterT < -50) rd.waterT = 25;                 // probe missing: assume 25 C for TDS
  rd.airT = dht.readTemperature();
  rd.rh = dht.readHumidity();

  float vPh = ads.computeVolts(ads.readADC_SingleEnded(0));
  float slope = (7.0 - 4.0) / (PH7_VOLTS - PH4_VOLTS);
  rd.ph = 7.0 + (vPh - PH7_VOLTS) * slope;

  float vTds = ads.computeVolts(ads.readADC_SingleEnded(1));
  float v25 = vTds / (1.0 + 0.02 * (rd.waterT - 25.0));
  rd.tds = TDS_K * (133.42 * v25 * v25 * v25 - 255.86 * v25 * v25 + 857.39 * v25) * 0.5;

  float vLdr = ads.computeVolts(ads.readADC_SingleEnded(2));
  rd.lux = max(0.0f, 30000.0f * vLdr / 3.3f);         // rough: calibrate against a lux meter

  float vTurb = ads.computeVolts(ads.readADC_SingleEnded(3));
  rd.ntu = max(0.0f, NTU_PER_VOLT * vTurb + NTU_OFFSET);

  noInterrupts(); unsigned long p = flowPulses; flowPulses = 0; interrupts();
  rd.flow = (p / (LOOP_MS / 1000.0)) / FLOW_HZ_PER_LPM;

  rd.level = readLevelPct();
}

bool valid(float v, float lo, float hi) { return !isnan(v) && v >= lo && v <= hi; }

// ---------------- control rules (mirror of hydro/controller.py) ----------------
void control() {
  unsigned long now = millis();
  alarms = "";
  if (!valid(rd.ph, 2, 12)) alarms += "ph;";
  if (!valid(rd.tds, 0, 3000)) alarms += "tds_ppm;";
  if (isnan(rd.airT)) alarms += "air_temp_c;humidity_pct;";

  // level: glitch rejection + 5-sample median
  float current = median(levelHist, levelCount);
  if (levelCount == 0 || fabs(rd.level - current) <= 15) {
    pushTo(levelHist, levelCount, rd.level); outCount = 0;
  } else {
    pushTo(levelOut, outCount, rd.level);
    float lo = levelOut[0], hi = levelOut[0];
    for (uint8_t i = 1; i < outCount; i++) { lo = min(lo, levelOut[i]); hi = max(hi, levelOut[i]); }
    if (outCount == 5 && hi - lo <= 15) {
      for (uint8_t i = 0; i < 5; i++) levelHist[i] = levelOut[i];
      levelCount = 5; outCount = 0;
    } else alarms += "level_glitch;";
  }
  float level = median(levelHist, levelCount);
  bool tdsOk = valid(rd.tds, 0, 3000);

  if (level < REFILL_ON) refilling = true; else if (level >= REFILL_OFF) refilling = false;
  if (tdsOk && rd.tds > sp.tdsHigh && level < REFILL_OFF + 5) diluting = true;
  if ((tdsOk && rd.tds <= sp.tdsHigh - DEADBAND * (sp.tdsHigh - sp.tdsLow)) || level >= REFILL_OFF + 5) diluting = false;
  if (rd.level >= HIGH_CUTOFF) refilling = diluting = false;         // trust "full" directly

  for (int i = 0; i < 8; i++) relay[i] = false;
  if (refilling || diluting) {
    if (valid(rd.ntu, 0, MAX_NTU)) { relay[REFILL] = true; relay[UV] = true; }   // UV interlock
    else relay[FRESH] = true;                                                    // fall back to mains
  }
  relay[CIRC] = !(level < DRY_RUN);
  bool toppingUp = relay[REFILL] || relay[FRESH];
  if (toppingUp) lastDoseMs = now;

  // pH: jump guard, then hysteresis band
  float ph = rd.ph;
  if (valid(ph, 2, 12) && !isnan(lastPh) && fabs(ph - lastPh) > 0.4 && now - lastPhMs < 10UL * 60000)
    phHoldUntil = now + 60UL * 60000;
  if (valid(ph, 2, 12)) { lastPh = ph; lastPhMs = now; }
  bool phUsable = valid(ph, 2, 12) && (long)(now - phHoldUntil) >= 0;
  if (!phUsable && valid(ph, 2, 12)) alarms += "ph_jump;";
  float phMargin = DEADBAND * (sp.phHigh - sp.phLow);
  if (!phUsable) phMode = 0;
  else if (ph > sp.phHigh) phMode = -1;
  else if (ph < sp.phLow) phMode = 1;
  else if ((phMode == -1 && ph <= sp.phHigh - phMargin) || (phMode == 1 && ph >= sp.phLow + phMargin)) phMode = 0;

  float tdsMargin = DEADBAND * (sp.tdsHigh - sp.tdsLow);
  if (!tdsOk) tdsDosing = false;
  else if (rd.tds < sp.tdsLow) tdsDosing = true;
  else if (rd.tds >= sp.tdsLow + tdsMargin) tdsDosing = false;

  bool canDose = now - lastDoseMs >= MIX_WAIT_MS && level > DRY_RUN + 10 && !toppingUp;
  if (canDose && (tdsDosing || phMode != 0)) {
    Relay pump = tdsDosing ? NUTRIENT : (phMode < 0 ? PH_DOWN : PH_UP);
    relay[pump] = true;
    pulseEndMs = now + (pump == NUTRIENT ? DOSE_PULSE_MS : PH_PULSE_MS);
    lastDoseMs = now;
  }

  struct tm t; time_t epoch = time(nullptr); localtime_r(&epoch, &t);
  bool photoperiod = epoch > 1600000000 && t.tm_hour >= LIGHT_ON_H && t.tm_hour < LIGHT_OFF_H;
  relay[GROW_LIGHT] = photoperiod && rd.lux < LUX_ON_BELOW;
  writeRelays();
}

// ---------------- networking ----------------
void onMessage(char* topic, byte* payload, unsigned int len) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, len)) return;
  const char* crop = doc["crop"] | "";
  for (const Setpoints& c : CROPS) if (strcmp(c.crop, crop) == 0) sp = c;
  if (doc["ph_low"].is<float>()) sp.phLow = doc["ph_low"];
  if (doc["ph_high"].is<float>()) sp.phHigh = doc["ph_high"];
  if (doc["tds_low"].is<float>()) sp.tdsLow = doc["tds_low"];
  if (doc["tds_high"].is<float>()) sp.tdsHigh = doc["tds_high"];
  Serial.printf("setpoints -> %s pH %.1f-%.1f TDS %.0f-%.0f\n", sp.crop, sp.phLow, sp.phHigh, sp.tdsLow, sp.tdsHigh);
}

void ensureMqtt() {
  if (mqtt.connected() || WiFi.status() != WL_CONNECTED) return;
  String id = String("hydro-") + TOWER_ID;
  if (mqtt.connect(id.c_str())) mqtt.subscribe((String("hydro/") + TOWER_ID + "/setpoints").c_str());
}

void publish() {
  JsonDocument s;
  s["ph"] = rd.ph; s["tds_ppm"] = rd.tds; s["water_temp_c"] = rd.waterT;
  s["air_temp_c"] = rd.airT; s["humidity_pct"] = rd.rh; s["lux"] = rd.lux;
  s["level_pct"] = rd.level; s["flow_lpm"] = rd.flow; s["filtered_ntu"] = rd.ntu;
  s["crop"] = sp.crop;
  char buf[384]; size_t n = serializeJson(s, buf);
  mqtt.publish((String("hydro/") + TOWER_ID + "/sensors").c_str(), buf, n);

  JsonDocument a;
  for (int i = 0; i < 8; i++) a[RELAY_NAMES[i]] = relay[i];
  a["alarms"] = alarms;
  n = serializeJson(a, buf);
  mqtt.publish((String("hydro/") + TOWER_ID + "/actuators").c_str(), buf, n);
}

void publishThingSpeak() {               // same field order as the Jalvriksha app
  if (THINGSPEAK_CHANNEL_ID == 0) return;
  ThingSpeak.setField(1, rd.airT);
  ThingSpeak.setField(2, rd.rh);
  ThingSpeak.setField(3, rd.lux);
  ThingSpeak.setField(4, rd.flow);
  ThingSpeak.setField(5, median(levelHist, levelCount));
  ThingSpeak.setField(6, rd.tds);
  ThingSpeak.setField(7, rd.ph);
  ThingSpeak.setField(8, relay[CIRC] ? 1 : 0);
  ThingSpeak.writeFields(THINGSPEAK_CHANNEL_ID, THINGSPEAK_WRITE_KEY);
}

void showLcd(uint8_t page) {
  lcd.clear();
  if (page == 0) {
    lcd.setCursor(0, 0); lcd.printf("pH %.2f  TDS %4.0f", rd.ph, rd.tds);
    lcd.setCursor(0, 1); lcd.printf("Lvl %3.0f%%  Flow %.1f", median(levelHist, levelCount), rd.flow);
    lcd.setCursor(0, 2); lcd.printf("Air %.1fC  RH %.0f%%", rd.airT, rd.rh);
    lcd.setCursor(0, 3); lcd.printf("Crop: %s", sp.crop);
  } else {
    lcd.setCursor(0, 0); lcd.printf("Pump %s Light %s", relay[CIRC] ? "ON " : "OFF", relay[GROW_LIGHT] ? "ON" : "OFF");
    lcd.setCursor(0, 1); lcd.printf("Refill %s UV %s", relay[REFILL] ? "ON " : "OFF", relay[UV] ? "ON" : "OFF");
    lcd.setCursor(0, 2); lcd.printf("Grey NTU %.1f", rd.ntu);
    lcd.setCursor(0, 3); lcd.print(alarms.length() ? alarms.substring(0, 20) : "System OK");
  }
}

void setup() {
  Serial.begin(115200);
  Wire.begin(D2, D1);
  for (int i = 0; i < 8; i++) relay[i] = false;
  writeRelays();                                      // everything OFF at boot
  lcd.init(); lcd.backlight(); lcd.print("Jalvriksha hydro");
  dht.begin(); waterProbe.begin();
  if (!ads.begin()) Serial.println("ADS1115 not found - check I2C wiring");
  ads.setGain(GAIN_ONE);                              // +/-4.096 V range
  pinMode(TRIG_PIN, OUTPUT); pinMode(ECHO_PIN, INPUT);
  pinMode(FLOW_PIN, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(FLOW_PIN), onFlowPulse, FALLING);

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  for (int i = 0; i < 20 && WiFi.status() != WL_CONNECTED; i++) delay(500);
  configTime(19800, 0, "pool.ntp.org");               // IST (UTC+5:30) for the photoperiod
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onMessage);
  mqtt.setBufferSize(512);
  ThingSpeak.begin(netTs);
}

void loop() {
  static unsigned long lastLoop = 0, lastPub = 0, lastTs = 0;
  static uint8_t page = 0;
  unsigned long now = millis();
  ensureMqtt();
  mqtt.loop();

  if (pulseEndMs && (long)(now - pulseEndMs) >= 0) {   // end a dosing pulse on time
    relay[NUTRIENT] = relay[PH_DOWN] = relay[PH_UP] = false;
    writeRelays();
    pulseEndMs = 0;
  }
  if (now - lastLoop >= LOOP_MS) {
    lastLoop = now;
    readSensors();
    control();
    showLcd(page); page ^= 1;
  }
  if (now - lastPub >= PUBLISH_MS && mqtt.connected()) { lastPub = now; publish(); }
  if (now - lastTs >= THINGSPEAK_MS && WiFi.status() == WL_CONNECTED) { lastTs = now; publishThingSpeak(); }
}
