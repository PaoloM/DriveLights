// DriveLights: front-panel drive bay lights for a 10" rack.
//
// A Wemos D1 mini, connected to Neuromancer over USB, drives two lights per bay:
//   - a plain 3 mm activity LED, flickered by the PC agent from live disk I/O
//   - an addressable RGB LED (PL9823 / WS2811-style), showing SMART health
//
// Wiring (D1 mini):
//   D5 (GPIO14) -> 220-330 ohm -> activity LED, bay 1 -> GND
//   D6 (GPIO12) -> 220-330 ohm -> activity LED, bay 2 -> GND
//   D4 (GPIO2)  -> 330 ohm -> DIN of RGB LED 1, DOUT of LED 1 -> DIN of LED 2
//   5V / GND    -> RGB LED power, with a 100 uF cap across them near the LEDs
// D4 is the only pin the NeoPixelBus UART1 method can use. The D1 mini's own blue
// LED is on the same pin, so it blinks faintly whenever the colors update.
//
// Serial protocol, 115200 baud, one ASCII command per line:
//   ?            -> replies "DRIVELIGHTS <version> <bays>" (the agent uses this to find the port)
//   A <n> <n>    activity brightness per bay, 0-255. Lights hold for ACT_HOLD_MS, so the
//                agent only needs to send while a disk is busy.
//   H <c> <c>    health per bay: o=ok w=warn b=bad s=asleep u=unknown (smartctl failed).
//                Must be refreshed within HEALTH_TIMEOUT_MS or every bay shows "no data".
//   L <n>        RGB brightness ceiling, 0-255 (default 160)
//   T            lamp test
// Unknown or malformed lines are ignored.

#include <Arduino.h>
#include <ESP8266WiFi.h>
#include <NeoPixelBus.h>

static const char *VERSION = "1.0";
static const uint8_t BAYS = 2;
static const uint8_t ACT_PINS[BAYS] = {D5, D6};

// PL9823 LEDs take RGB order. For WS2812B / SK6812 use NeoGrbFeature instead.
typedef NeoRgbFeature ColorOrder;
static NeoPixelBus<ColorOrder, NeoEsp8266Uart1800KbpsMethod> strip(BAYS);

static const uint32_t ACT_HOLD_MS = 120;
static const uint32_t HEALTH_TIMEOUT_MS = 30000;

enum Health : uint8_t { H_NODATA, H_OK, H_WARN, H_BAD, H_SLEEP, H_UNKNOWN };

static Health health[BAYS] = {H_NODATA, H_NODATA};
static uint32_t healthAt = 0;
static bool healthSeen = false;
static uint8_t actLevel[BAYS] = {0, 0};
static uint32_t actAt[BAYS] = {0, 0};
static uint8_t ceiling = 160;

static char line[64];
static uint8_t lineLen = 0;

static Health parseHealth(char c) {
  switch (c) {
    case 'o': return H_OK;
    case 'w': return H_WARN;
    case 'b': return H_BAD;
    case 's': return H_SLEEP;
    case 'u': return H_UNKNOWN;
    default:  return H_NODATA;
  }
}

static RgbColor scaled(uint8_t r, uint8_t g, uint8_t b, uint16_t level) {
  // level 0-255 is multiplied by the brightness ceiling
  uint32_t k = (uint32_t)level * ceiling;  // 0..65025
  return RgbColor((r * k) / 65025, (g * k) / 65025, (b * k) / 65025);
}

// 0-255 triangle wave with the given period, for breathing effects
static uint8_t triangle(uint32_t now, uint32_t periodMs) {
  uint32_t p = now % periodMs;
  uint32_t half = periodMs / 2;
  uint32_t v = p < half ? p : periodMs - p;
  return (v * 255) / half;
}

static RgbColor colorFor(Health h, uint32_t now) {
  switch (h) {
    case H_OK:      return scaled(0, 255, 0, 90);
    case H_WARN:    return scaled(255, 110, 0, 200);
    case H_BAD:     return (now % 1000) < 500 ? scaled(255, 0, 0, 255) : RgbColor(0);
    case H_SLEEP:   return scaled(0, 255, 0, 14);
    case H_UNKNOWN: return scaled(150, 0, 255, 120);
    case H_NODATA:
    default:        return scaled(0, 60, 255, 20 + (triangle(now, 3000) * 160) / 255);
  }
}

static void lampTest() {
  const RgbColor seq[] = {RgbColor(255, 0, 0), RgbColor(0, 255, 0), RgbColor(0, 0, 255)};
  for (const RgbColor &c : seq) {
    for (uint8_t i = 0; i < BAYS; i++) {
      strip.SetPixelColor(i, c.Dim(ceiling));
      analogWrite(ACT_PINS[i], 255);
    }
    strip.Show();
    delay(250);
  }
  for (uint8_t i = 0; i < BAYS; i++) analogWrite(ACT_PINS[i], 0);
  strip.ClearTo(RgbColor(0));
  strip.Show();
}

// Reads up to BAYS space-separated integers after the command letter.
static uint8_t parseInts(const char *s, int *out) {
  uint8_t n = 0;
  while (*s && n < BAYS) {
    while (*s == ' ') s++;
    if (!*s) break;
    if (*s < '0' || *s > '9') break;
    out[n++] = atoi(s);
    while (*s >= '0' && *s <= '9') s++;
  }
  return n;
}

static void handleLine(const char *s, uint32_t now) {
  switch (s[0]) {
    case '?':
      Serial.printf("DRIVELIGHTS %s %u\n", VERSION, BAYS);
      break;
    case 'A': {
      int v[BAYS];
      uint8_t n = parseInts(s + 1, v);
      for (uint8_t i = 0; i < n; i++) {
        actLevel[i] = constrain(v[i], 0, 255);
        actAt[i] = now;
      }
      break;
    }
    case 'H': {
      const char *p = s + 1;
      for (uint8_t i = 0; i < BAYS; i++) {
        while (*p == ' ') p++;
        if (!*p) break;
        health[i] = parseHealth(*p++);
      }
      healthAt = now;
      healthSeen = true;
      break;
    }
    case 'L': {
      int v[1];
      if (parseInts(s + 1, v) == 1) ceiling = constrain(v[0], 0, 255);
      break;
    }
    case 'T':
      lampTest();
      break;
  }
}

static void readSerial(uint32_t now) {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      line[lineLen] = 0;
      if (lineLen) handleLine(line, now);
      lineLen = 0;
    } else if (lineLen < sizeof(line) - 1) {
      line[lineLen++] = c;
    } else {
      lineLen = 0;  // overlong line: drop it
    }
  }
}

void setup() {
  // No Wi-Fi needed; turning the radio off also keeps its interrupts away from LED timing.
  WiFi.mode(WIFI_OFF);
  WiFi.forceSleepBegin();

  Serial.begin(115200);
  analogWriteRange(255);
  analogWriteFreq(1000);
  for (uint8_t i = 0; i < BAYS; i++) {
    pinMode(ACT_PINS[i], OUTPUT);
    analogWrite(ACT_PINS[i], 0);
  }
  strip.Begin();
  lampTest();
  Serial.printf("\nDRIVELIGHTS %s %u\n", VERSION, BAYS);
}

void loop() {
  uint32_t now = millis();
  readSerial(now);

  bool stale = !healthSeen || (now - healthAt) > HEALTH_TIMEOUT_MS;

  for (uint8_t i = 0; i < BAYS; i++) {
    bool active = actLevel[i] && (now - actAt[i]) < ACT_HOLD_MS && !stale;
    analogWrite(ACT_PINS[i], active ? actLevel[i] : 0);
    strip.SetPixelColor(i, colorFor(stale ? H_NODATA : health[i], now));
  }

  if (strip.CanShow()) strip.Show();
  delay(10);
}
