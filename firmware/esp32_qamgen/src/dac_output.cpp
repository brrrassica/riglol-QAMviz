#include "dac_output.h"
#include "qam_mapper.h"
#include "sync.h"
#include "prbs.h"
#include "driver/dac_continuous.h"
#include "esp_chip_info.h"
#include <Arduino.h>
#include <string.h>

static dac_continuous_handle_t g_dac = nullptr;
static bool g_streaming = false;
static uint32_t g_frames = 0;
static size_t g_loaded = 0;
static size_t g_buf_bytes = 0;
static uint32_t g_sample_rate = 0;
static uint32_t g_cfg_hash = 0;
static char g_last_error[64] = "ok";
static uint8_t g_buf[2048];
static volatile uint32_t g_dma_convert_done_count = 0;
static volatile uint32_t g_dma_stop_count = 0;
static volatile uint32_t g_frame_pulse_every = 4; // default: 2048-byte cyclic buffer / 512-byte descriptors; recomputed by dac_output_start()

static bool IRAM_ATTR on_dac_convert_done(dac_continuous_handle_t, const dac_event_data_t *, void *) {
  uint32_t n = ++g_dma_convert_done_count;
  uint32_t every = g_frame_pulse_every;
  if (every == 0) every = 1;
  // Best-effort frame marker. Callback rate is per DMA descriptor; every is
  // scaled so the pulse marks one full traversal of the cyclic TX buffer,
  // i.e. the 1024/sps-symbol repeat that starts with the training burst.
  if ((n % every) == 0) {
    sync_pulse_frame_start_isr();
  }
  return false;
}

static bool IRAM_ATTR on_dac_stop(dac_continuous_handle_t, const dac_event_data_t *, void *) {
  g_dma_stop_count++;
  return false;
}

static void set_err(const char *msg) { strlcpy(g_last_error, msg, sizeof(g_last_error)); }

static uint32_t cfg_hash(const QamConfig &cfg) {
  uint32_t h = 2166136261u;
  const uint8_t *p = (const uint8_t *)&cfg;
  for (size_t i = 0; i < sizeof(QamConfig); ++i) { h ^= p[i]; h *= 16777619u; }
  return h;
}

bool dac_output_init() {
  esp_chip_info_t info;
  esp_chip_info(&info);
  if (info.revision != 100) {
    set_err("not ECO1 rev100");
    return false;
  }
  set_err("ok");
  return true;
}

static float rrc_tap(float t, float beta) {
  if (fabsf(t) < 1e-6f) return 1.0f - beta + (4.0f * beta / (float)M_PI);
  if (beta > 0.0f && fabsf(fabsf(4.0f * beta * t) - 1.0f) < 1e-6f) {
    return (beta / sqrtf(2.0f)) * ((1.0f + 2.0f / (float)M_PI) * sinf((float)M_PI / (4.0f * beta)) +
                                   (1.0f - 2.0f / (float)M_PI) * cosf((float)M_PI / (4.0f * beta)));
  }
  float num = sinf((float)M_PI * t * (1.0f - beta)) + 4.0f * beta * t * cosf((float)M_PI * t * (1.0f + beta));
  float den = (float)M_PI * t * (1.0f - powf(4.0f * beta * t, 2.0f));
  return num / den;
}

static bool build_buffer(const QamConfig &cfg) {
  QamConfig scfg = cfg;
  if (!(scfg.gain > 0.0f) || scfg.gain > 1.0f) scfg.gain = 0.8f;
  // Defensive guard for configs that bypass UART validation: clamp to the
  // largest gain that keeps the outer constellation points inside the 8-bit
  // DAC code range (64-QAM would silently clip them).
  const float maxGain = qam_gain_limit(scfg.modulation);
  if (scfg.gain > maxGain) scfg.gain = maxGain;
  const uint32_t sps = scfg.sps ? scfg.sps : 8;
  // Defensive guard for configs that bypass UART validation: the cyclic
  // buffer must hold at least one full symbol, and the RRC tap table needs
  // sps <= 16 (see build_buffer RRC branch and ctrl_uart configure).
  if (sps < 1 || sps > 16) {
    set_err("unsupported sps");
    return false;
  }
  const size_t symbols = (sizeof(g_buf) / 2) / sps;
  if (symbols == 0) {
    set_err("sps too large");
    return false;
  }
  g_buf_bytes = symbols * sps * 2;
  const bool is_rrc = strcmp(scfg.shape, "rrc") == 0;

  // Precompute symbol normalized I/Q.
  static float symI[sizeof(g_buf) / 2];
  static float symQ[sizeof(g_buf) / 2];
  const size_t maxSym = symbols;
  Prbs7 prbs((uint8_t)(scfg.seed ? (scfg.seed & 0x7F) : 0x7F));
  for (size_t s = 0; s < maxSym; ++s) {
    IqCode c = symbol_to_codes(scfg, (uint16_t)s, prbs);
    // Convert DAC code back to normalized-ish float around 0 for shaping, then re-map.
    symI[s] = ((float)c.i - 128.0f) / (127.0f * scfg.gain);
    symQ[s] = ((float)c.q - 128.0f) / (127.0f * scfg.gain);
  }

  if (!is_rrc) {
    // Rectangular path (original behavior).
    Prbs7 prbs2((uint8_t)(scfg.seed ? (scfg.seed & 0x7F) : 0x7F));
    for (size_t s = 0; s < symbols; ++s) {
      IqCode c = symbol_to_codes(scfg, (uint16_t)s, prbs2);
      for (uint32_t k = 0; k < sps; ++k) {
        size_t idx = (s * sps + k) * 2;
        g_buf[idx + 0] = c.i;
        g_buf[idx + 1] = c.q;
      }
    }
    return true;
  }

  // RRC shaping (scaffold): periodic convolution over cyclic symbol buffer.
  const float beta = 0.35f;
  const int span = 4; // symbols on each side
  // Build taps per sample offset.
  float taps[9 * 16]; // max span 4, sps 16
  const int tapLen = (2 * span + 1) * (int)sps;
  if (tapLen > (int)(sizeof(taps) / sizeof(taps[0]))) {
    set_err("rrc tap buffer too small");
    return false;
  }
  for (int i = 0; i < tapLen; ++i) {
    int k = i - span * (int)sps;
    float t = (float)k / (float)sps;
    taps[i] = rrc_tap(t, beta);
  }
  // Normalize to unit DC gain. The convolution below strides taps by sps
  // (one tap per symbol per phase), so amplitude preservation requires each
  // sps-tap polyphase subfilter to sum to 1, i.e. total tap sum = sps.
  // Unit-energy normalization here attenuated the shaped waveform by
  // sqrt(sps) versus the rect path's symbol amplitude.
  float norm = 0.0f;
  for (int i = 0; i < tapLen; ++i) norm += taps[i];
  norm /= (float)sps;
  if (!(norm > 0.0f)) norm = 1.0f;
  for (int i = 0; i < tapLen; ++i) taps[i] /= norm;

  for (size_t s = 0; s < maxSym; ++s) {
    for (uint32_t k = 0; k < sps; ++k) {
      float yi = 0.0f, yq = 0.0f;
      for (int m = -span; m <= span; ++m) {
        int ss = (int)s - m;
        while (ss < 0) ss += (int)maxSym;
        ss %= (int)maxSym;
        float tap = taps[(m + span) * (int)sps + k];
        yi += symI[ss] * tap;
        yq += symQ[ss] * tap;
      }
      float vi = 128.0f + 127.0f * scfg.gain * yi;
      float vq = 128.0f + 127.0f * scfg.gain * yq;
      if (vi < 0) vi = 0; if (vi > 255) vi = 255;
      if (vq < 0) vq = 0; if (vq > 255) vq = 255;
      size_t idx = (s * sps + k) * 2;
      g_buf[idx + 0] = (uint8_t)lroundf(vi);
      g_buf[idx + 1] = (uint8_t)lroundf(vq);
    }
  }
  return true;
}

bool dac_output_start(const QamConfig &cfg) {
  dac_output_stop();
  if (!dac_output_init()) return false;
  if (!build_buffer(cfg)) { set_err("buffer build failed"); return false; }

  g_sample_rate = cfg.symbol_rate * cfg.sps;
  g_cfg_hash = cfg_hash(cfg);
  g_dma_convert_done_count = 0;
  g_dma_stop_count = 0;
  dac_continuous_config_t dcfg = {};
  dcfg.chan_mask = DAC_CHANNEL_MASK_ALL;
  dcfg.desc_num = 8;
  dcfg.buf_size = 512;
  // on_convert_done fires once per DMA descriptor (buf_size above), not once
  // per ring slot. Pulse once per full traversal of the cyclic TX buffer
  // (g_buf_bytes, holding 1024/sps symbols), so frame-start markers align
  // with the buffer/training repeat instead of a fictional 1024-symbol frame.
  g_frame_pulse_every = (uint32_t)(g_buf_bytes / dcfg.buf_size);
  if (g_frame_pulse_every == 0) g_frame_pulse_every = 1;
  // In ALTER mode ESP-IDF consumes DMA bytes at freq_hz, alternating channels,
  // so each DAC converts at freq_hz/2. Double the rate to achieve the intended
  // per-DAC sample rate (symbol_rate * sps).
  dcfg.freq_hz = g_sample_rate * 2;
  dcfg.offset = 0;
  dcfg.clk_src = DAC_DIGI_CLK_SRC_DEFAULT;
  dcfg.chan_mode = DAC_CHANNEL_MODE_ALTER;

  esp_err_t e = dac_continuous_new_channels(&dcfg, &g_dac);
  if (e != ESP_OK) { set_err("new_channels failed"); return false; }

  dac_event_callbacks_t cbs = {};
  cbs.on_convert_done = on_dac_convert_done;
  cbs.on_stop = on_dac_stop;
  e = dac_continuous_register_event_callback(g_dac, &cbs, nullptr);
  if (e != ESP_OK) {
    set_err("register_event_callback failed");
    dac_continuous_del_channels(g_dac);
    g_dac = nullptr;
    return false;
  }

  e = dac_continuous_enable(g_dac);
  if (e != ESP_OK) { set_err("enable failed"); dac_continuous_del_channels(g_dac); g_dac=nullptr; return false; }
  g_loaded = 0;
  e = dac_continuous_write_cyclically(g_dac, g_buf, g_buf_bytes, &g_loaded);
  if (e != ESP_OK) { set_err("write_cyclically failed"); dac_output_stop(); return false; }
  g_streaming = true;
  g_frames++;
  sync_pulse_frame_start();
  set_err("ok");
  return true;
}

void dac_output_stop() {
  if (g_dac) {
    dac_continuous_disable(g_dac);
    dac_continuous_del_channels(g_dac);
    g_dac = nullptr;
  }
  g_streaming = false;
}

DacStatus dac_output_status() {
  DacStatus s = {};
  s.streaming = g_streaming;
  s.sample_rate = g_sample_rate;
  s.frames_emitted = g_frames;
  s.loaded_bytes = g_loaded;
  s.buf_bytes = g_buf_bytes;
  s.config_hash = g_cfg_hash;
  s.dma_convert_done_count = g_dma_convert_done_count;
  s.dma_stop_count = g_dma_stop_count;
  return s;
}

const char *dac_output_last_error() { return g_last_error; }