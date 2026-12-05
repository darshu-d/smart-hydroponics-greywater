// Copy this file to secrets.h and fill in your own values. secrets.h is git-ignored.
#pragma once

#define WIFI_SSID        "your-wifi-name"
#define WIFI_PASSWORD    "your-wifi-password"

#define MQTT_HOST        "192.168.1.50"     // Raspberry Pi / laptop running Mosquitto
#define MQTT_PORT        1883
#define TOWER_ID         "tower1"

// Optional: ThingSpeak channel used by the Jalvriksha Flutter app (fields 1-7).
#define THINGSPEAK_CHANNEL_ID  0UL           // 0 = disabled
#define THINGSPEAK_WRITE_KEY   "your-write-api-key"
