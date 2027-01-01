#include "ctrl_uart.h"
#include "dac_output.h"
#include "qam_mapper.h"
#include <math.h>
#include <stdlib.h>

static String g_line;

// A JSON number ends at the end of the document, whitespace, or a delimiter.
static bool json_value_end(char c) {
  return c == '\0' || c == ' ' || c == '\t' || c == ',' || c == '}';
}

// True if the key is present in the JSON document (with a value following).
static bool json_has_key(const String &s, const char *key) {
  String pat = String("\"") + key + "\"";
  int k = s.indexOf(pat);
  if (k < 0) return false;
  return s.indexOf(':', k + pat.length()) >= 0;
}

static bool json_get_string(const String &s, const char *key, char *out, size_t outLen) {
  String pat = String("\"") + key + "\"";
  int k = s.indexOf(pat);
  if (k < 0) return false;
  int colon = s.indexOf(':', k + pat.length());
  if (colon < 0) return false;
  int q1 = s.indexOf('"', colon + 1);
  if (q1 < 0) return false;
  int q2 = s.indexOf('"', q1 + 1);
  if (q2 < 0) return false;
  String v = s.substring(q1 + 1, q2);
  strlcpy(out, v.c_str(), outLen);
  return true;
}

static bool json_get_u32(const String &s, const char *key, uint32_t &out) {
  String pat = String("\"") + key + "\"";
  int k = s.indexOf(pat);
  if (k < 0) return false;
  int colon = s.indexOf(':', k + pat.length());
  if (colon < 0) return false;
  // skip spaces
  int i = colon + 1;
  while (i < (int)s.length() && (s[i] == ' ' || s[i] == '\t')) i++;
  if (i >= (int)s.length()) return false;
  const char *p = s.c_str() + i;
  // Reject a leading '-' (strtoul would wrap it to a huge unsigned value) and
  // anything that is not a digit.
  if (*p < '0' || *p > '9') return false;
  uint32_t v = 0;
  while (*p >= '0' && *p <= '9') {
    uint32_t d = (uint32_t)(*p - '0');
    if (v > (0xFFFFFFFFu - d) / 10u) return false;  // overflow
    v = v * 10u + d;
    p++;
  }
  // Reject trailing garbage such as "8foo".
  if (!json_value_end(*p)) return false;
  out = v;
  return true;
}

static bool json_get_float(const String &s, const char *key, float &out) {
  String pat = String("\"") + key + "\"";
  int k = s.indexOf(pat);
  if (k < 0) return false;
  int colon = s.indexOf(':', k + pat.length());
  if (colon < 0) return false;
  int i = colon + 1;
  while (i < (int)s.length() && (s[i] == ' ' || s[i] == '\t')) i++;
  const char *p = s.c_str() + i;
  char *endp = nullptr;
  float v = strtof(p, &endp);
  if (endp == p) return false;
  // Reject trailing garbage ("0.8x") and non-finite values (nan/inf).
  if (!json_value_end(*endp)) return false;
  if (!isfinite(v)) return false;
  out = v;
  return true;
}

static void emit_status(const QamConfig &cfg) {
  DacStatus st = dac_output_status();
  Serial.printf("{\"ok\":true,\"cmd\":\"status\",\"streaming\":%s,\"symbol_rate\":%u,\"sps\":%u,\"sample_rate\":%u,\"gain\":%.3f,\"modulation\":\"%s\",\"shape\":\"%s\",\"seed\":%u,\"frames\":%u,\"loaded\":%u,\"buf_bytes\":%u,\"config_hash\":\"%08x\",\"dma_done\":%u,\"dma_stop\":%u,\"uptime_s\":%.2f,\"last_error\":\"%s\"}\n",
                st.streaming ? "true" : "false", cfg.symbol_rate, cfg.sps, st.sample_rate, cfg.gain,
                cfg.modulation, cfg.shape, cfg.seed, st.frames_emitted, (unsigned)st.loaded_bytes,
                (unsigned)st.buf_bytes, (unsigned)st.config_hash, (unsigned)st.dma_convert_done_count,
                (unsigned)st.dma_stop_count, millis() / 1000.0, dac_output_last_error());
}

static void emit_ok(const char *cmd, const char *msg = "ok") {
  Serial.printf("{\"ok\":true,\"cmd\":\"%s\",\"msg\":\"%s\"}\n", cmd, msg);
}
static void emit_err(const char *cmd, const char *msg) {
  Serial.printf("{\"ok\":false,\"cmd\":\"%s\",\"error\":\"%s\"}\n", cmd, msg);
}

void ctrl_uart_init(uint32_t baud) {
  Serial.begin(baud);
  g_line.reserve(256);
}

void ctrl_uart_poll(QamConfig &active, QamConfig &pending, bool &pendingValid) {
  while (Serial.available()) {
    char ch = (char)Serial.read();
    if (ch == '\n' || ch == '\r') {
      if (g_line.length() == 0) continue;
      String s = g_line;
      g_line = "";
      char cmd[24] = {};
      if (!json_get_string(s, "cmd", cmd, sizeof(cmd))) { emit_err("unknown", "missing cmd"); continue; }

      if (strcmp(cmd, "configure") == 0) {
        QamConfig c = pendingValid ? pending : active;
        json_get_string(s, "modulation", c.modulation, sizeof(c.modulation));
        json_get_string(s, "shape", c.shape, sizeof(c.shape));
        // Reject present-but-malformed numeric fields (trailing garbage,
        // overflow, nan/inf) instead of silently keeping the previous value.
        bool ok = true;
        if (json_has_key(s, "symbol_rate") && !json_get_u32(s, "symbol_rate", c.symbol_rate)) ok = false;
        if (json_has_key(s, "sps") && !json_get_u32(s, "sps", c.sps)) ok = false;
        if (json_has_key(s, "seed") && !json_get_u32(s, "seed", c.seed)) ok = false;
        if (json_has_key(s, "gain") && !json_get_float(s, "gain", c.gain)) ok = false;
        if (!ok) { emit_err("configure", "malformed numeric field"); continue; }
        if (strcmp(c.modulation, "qam16") != 0 && strcmp(c.modulation, "qam64") != 0) {
          emit_err("configure", "unsupported modulation");
          continue;
        }
        if (strcmp(c.shape, "rect") != 0 && strcmp(c.shape, "rrc") != 0) {
          emit_err("configure", "unsupported shape");
          continue;
        }
        if (c.sps == 0) c.sps = 8;
        // sps feeds the fixed 2048-byte cyclic buffer and the 16-phase RRC
        // tap table; larger values would overflow those or yield a zero-byte
        // cycle. Cap at the supported maximum instead of streaming nothing.
        if (c.sps > 16) {
          emit_err("configure", "unsupported sps");
          continue;
        }
        if (c.symbol_rate == 0) c.symbol_rate = 20000;
        if (!(c.gain > 0.0f) || c.gain > 1.0f) c.gain = 0.8f;
        // Clamp to the largest gain that keeps the outer constellation points
        // inside the 8-bit DAC code range (64-QAM would silently clip them).
        const float maxGain = qam_gain_limit(c.modulation);
        if (c.gain > maxGain) c.gain = maxGain;
        pending = c;
        pendingValid = true;
        emit_ok("configure", "pending config stored; apply with start/restart");
      } else if (strcmp(cmd, "start") == 0) {
        if (pendingValid) { active = pending; pendingValid = false; }
        if (dac_output_start(active)) emit_status(active);
        else emit_err("start", dac_output_last_error());
      } else if (strcmp(cmd, "stop") == 0) {
        dac_output_stop();
        emit_ok("stop");
      } else if (strcmp(cmd, "restart") == 0) {
        if (pendingValid) { active = pending; pendingValid = false; }
        dac_output_stop();
        if (dac_output_start(active)) emit_status(active);
        else emit_err("restart", dac_output_last_error());
      } else if (strcmp(cmd, "status") == 0) {
        emit_status(active);
      } else if (strcmp(cmd, "selftest") == 0) {
        char buf[256];
        bool ok = qam_selftest(buf, sizeof(buf));
        Serial.printf("{\"ok\":%s,\"cmd\":\"selftest\",\"detail\":\"%s\"}\n", ok ? "true" : "false", buf);
      } else {
        emit_err(cmd, "unknown cmd");
      }
    } else {
      if (g_line.length() < 512) g_line += ch;
    }
  }
}