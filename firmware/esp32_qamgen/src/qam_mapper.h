#pragma once
#include <Arduino.h>
#include "qam_config.h"
#include "prbs.h"

struct IqCode {
  uint8_t i;
  uint8_t q;
};

IqCode qam16_map(uint8_t bits4, float gain);
IqCode qam64_map(uint8_t bits6, float gain);
// Largest gain that keeps the modulation's outer PAM level inside the 8-bit
// DAC code range: 1.0 for qam16, sqrt(42)/7 for qam64 (its ±7 outer level
// with norm 1/sqrt(42) maps above code 255 at higher gains).
float qam_gain_limit(const char *modulation);
IqCode symbol_to_codes(const QamConfig &cfg, uint16_t symbolIndex, Prbs7 &prbs);
bool qam_selftest(char *out, size_t outLen);