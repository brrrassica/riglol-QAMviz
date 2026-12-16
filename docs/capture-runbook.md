# M2 Capture Runbook (readiness)

## Preflight

```bash
scripts/doctor.sh
PYTHONPATH=host /tmp/opencode/qamviz-venv/bin/python -m qamviz doctor --resource usb:0x1AB1:0x04CE
```

Check:
- ESP32 on `/dev/ttyUSB0` (CP210x) if using `--esp32-port`
- Rigol DS1054Z `usb:0x1AB1:0x04CE` visible in `riglol usb list --json`
- omariglol release gate still applies to M0/M3 completeness; v0.1.9 is investigation-only

## Capture

```bash
PYTHONPATH=host /tmp/opencode/qamviz-venv/bin/python -m qamviz capture \
  --preset lab16qam \
  --resource usb:0x1AB1:0x04CE \
  --esp32-port /dev/ttyUSB0 \
  --out artifacts/run-$(date -u +%Y%m%dT%H%M%SZ)
```

Notes:
- `qamviz capture` runs read-only preflight (`riglol` bin, `usb list`, resource visible). If preflight fails, it writes `session.json` with `status=preflight_failed` and exits `2`. Use `--force` only when you intentionally want to attempt capture anyway.
- If `--esp32-port` is given, the preset (modulation, symbol rate, sps, gain, shape, seed) is sent to the generator and applied with `restart` after preflight and before any scope capture. If that fails, it writes `session.json` with `status=esp32_failed` and exits `1`.
- Capture prelude sets `:TIM:MODE MAIN` and `:RUN` before `riglol capture`.
- For crisp X-Y scope screenshots, use `:DISP:TYPE DOTS`, `:DISP:CLE`, brief `:RUN`, then grab `:DISP:DATA?` while still running — do not `:STOP` in X-Y mode (see the DS1054Z X-Y caveat in README). YT mode is required for waveform capture.

## Artifacts

Expected on success: `ch1.npy`, `ch2.npy`, `iq-time.png`, `constellation.png`, `session.json` with config hash, git head, preflight, ESP32 configure/restart/status result (optional), sync, and metrics.