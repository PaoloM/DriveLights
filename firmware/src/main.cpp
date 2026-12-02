// DriveLights: front-panel drive bay lights for a 10" rack.
//
// A Wemos D1 mini, passed through over USB to freeside (a Windows VM), drives one addressable RGB
// pixel (cut from a 5 V WS2812B-type strip) per bay, for up to four bays:
//   - dark while the drive is healthy and idle (or asleep, or the bay is empty)
//   - flickering blue while the drive is reading or writing
//   - solid red for a fault, solid amber for a warning, solid purple if unreadable
//     (a busy faulty drive alternates blue flicker and red, then settles on red)
//   - all bays breathing faint white when freeside stops sending data
//
// Wiring (D1 mini):
//   D4 (GPIO2)  -> 330 ohm -> DI of pixel 1, then DO -> DI bay by bay
//   5V / GND    -> + and G of every pixel, with a 100 uF cap across them near the first one
// D4 is the only pin the NeoPixelBus UART1 method can use. The D1 mini's own blue
// LED is on the same pin, so it blinks faintly whenever the colors update.
//
// Serial protocol, 115200 baud, one ASCII command per line:
//   ?            -> replies "DRIVELIGHTS <version> <bays>" (the agent uses this to find the port)
//   A <n> ...    activity level per bay, 0-255. Held for ACT_HOLD_MS, so the agent only
//                needs to send while a disk is busy.
//   H <c> ...    health per bay: o=ok w=warn b=bad s=asleep u=unknown (smartctl failed)
//                -=no drive in this bay. Bays left out of the line count as "-".
//                Must be refreshed within HEALTH_TIMEOUT_MS or every bay shows "no data".
//   L <n>        brightness ceiling, 0-255 (default 160)
//   T            lamp test
// Unknown or malformed lines are ignored.

#include <Arduino.h>
#include <ESP8266WiFi.h>
#include <NeoPixelBus.h>

static const char *VERSION = "2.0";
static const uint8_t BAYS = 4;

// WS2812B strip pixels are GRB order. If the power-up lamp test doesn't go red, green,
// blue, try NeoRgbFeature (through-hole WS2811 / PL9823) or NeoBrgFeature.
typedef NeoGrbFeature ColorOrder;
static NeoPixelBus<ColorOrder, NeoEsp8266Uart1800KbpsMethod> strip(BAYS);

static const uint32_t ACT_HOLD_MS = 120;
static const uint32_t FLICKER_MS = 40;
static const uint32_t HEALTH_TIMEOUT_MS = 30000;

enum Health : uint8_t { H_NODATA, H_OK, H_WARN, H_BAD, H_SLEEP, H_UNKNOWN, H_EMPTY };

static Health health[BAYS] = {};
static uint32_t healthAt = 0;
static bool healthSeen = false;
static uint8_t actLevel[BAYS] = {};
static uint32_t actAt[BAYS] = {};
static bool flickerOn[BAYS] = {};
static uint32_t flickerAt = 0;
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
    default:  return H_EMPTY;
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

// Status color when the drive isn't busy. Healthy and sleeping drives stay dark.
static RgbColor statusColor(Health h, uint32_t now) {
  switch (h) {
    case H_BAD:     return scaled(255, 0, 0, 255);
    case H_WARN:    return scaled(255, 110, 0, 200);
    case H_UNKNOWN: return scaled(150, 0, 255, 140);
    case H_NODATA:  return scaled(255, 255, 255, 4 + (triangle(now, 4000) * 36) / 255);
    default:        return RgbColor(0);
  }
}

static void lampTest() {
  const RgbColor seq[] = {RgbColor(255, 0, 0), RgbColor(0, 255, 0), RgbColor(0, 0, 255)};
  for (const RgbColor &c : seq) {
    strip.ClearTo(c.Dim(ceiling));
    strip.Show();
    delay(250);
  }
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
        health[i] = *p ? parseHealth(*p++) : H_EMPTY;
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
  strip.Begin();
  lampTest();
  Serial.printf("\nDRIVELIGHTS %s %u\n", VERSION, BAYS);
}

void loop() {
  uint32_t now = millis();
  readSerial(now);

  bool stale = !healthSeen || (now - healthAt) > HEALTH_TIMEOUT_MS;

  // Re-roll the flicker every FLICKER_MS, like a disk LED: the busier the drive,
  // the more of the time it's lit.
  bool reroll = now - flickerAt >= FLICKER_MS;
  if (reroll) flickerAt = now;

  for (uint8_t i = 0; i < BAYS; i++) {
    bool active = actLevel[i] && (now - actAt[i]) < ACT_HOLD_MS && !stale;
    if (reroll) flickerOn[i] = active && (uint8_t)random(256) < actLevel[i];
    RgbColor c = flickerOn[i] && active ? scaled(0, 40, 255, actLevel[i])
                                        : statusColor(stale ? H_NODATA : health[i], now);
    strip.SetPixelColor(i, c);
  }

  if (strip.CanShow()) strip.Show();
  delay(5);
}
