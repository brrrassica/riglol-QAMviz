from __future__ import annotations
import json, time
from dataclasses import dataclass

try:
    import serial  # type: ignore
except Exception:  # pragma: no cover
    serial = None

@dataclass
class Esp32Status:
    ok: bool
    raw: dict

class Esp32Link:
    def __init__(self, port: str = "/dev/ttyUSB0", baud: int = 115200, timeout: float = 1.0):
        if serial is None:
            raise RuntimeError("pyserial is required for esp32_link")
        self.port = port
        self.baud = baud
        self.timeout = timeout
        self.ser = None
        # Trailing partial line carried across command() calls.
        self._rx_buf = bytearray()

    def open(self):
        if self.ser is not None:
            self.close()
        self.ser = serial.Serial(self.port, self.baud, timeout=self.timeout)
        try:
            self.ser.setDTR(False); self.ser.setRTS(True); time.sleep(0.1)
            self.ser.setRTS(False); time.sleep(0.2)
            self.ser.reset_input_buffer()
            self._rx_buf = bytearray()
        except Exception:
            self.ser.close()
            self.ser = None
            raise
        return self

    def close(self):
        if self.ser:
            self.ser.close()
            self.ser = None

    def __enter__(self):
        return self.open()

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def command(self, obj: dict, wait: float = 0.3, idle: float = 0.2, max_wait: float = 2.0) -> list[dict]:
        """Send a JSON command and drain replies until the line goes idle.

        Instead of a fixed sleep, keep reading until no bytes have arrived for
        `idle` seconds after the first reply, or `max_wait` seconds elapse.
        `wait` is kept for compatibility and used as the minimum idle window.
        """
        if not self.ser:
            raise RuntimeError("serial not open")
        self.ser.write((json.dumps(obj) + "\n").encode())
        out = []
        # Resume any trailing partial line left over from the previous
        # command() call, so replies split across calls are not dropped.
        buf = self._rx_buf
        start = time.monotonic()
        deadline = start + max_wait
        last_rx = None
        idle_gap = max(idle, wait)
        while time.monotonic() < deadline:
            if self.ser.in_waiting:
                # Accumulate bytes; a reply may arrive split across USB/UART
                # chunks, so only parse once a full "\n"-terminated record is
                # buffered. A trailing partial line is kept for the next read
                # (persisted on self below, since buf is local).
                data = self.ser.read(self.ser.in_waiting or 1)
                if data:
                    # Partial bytes count as activity too, so a reply
                    # dribbling in byte-by-byte does not trip the idle break.
                    last_rx = time.monotonic()
                    buf += data
                while b"\n" in buf:
                    line, _, rest = bytes(buf).partition(b"\n")
                    buf = bytearray(rest)
                    text = line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        out.append(json.loads(text))
                    except Exception:
                        out.append({"ok": False, "raw": text})
                    last_rx = time.monotonic()
                continue
            if last_rx is not None and time.monotonic() - last_rx >= idle_gap:
                break
            time.sleep(0.01)
        # Keep any trailing partial line for the next command() call.
        self._rx_buf = buf
        return out

    def status(self) -> Esp32Status:
        msgs = self.command({"cmd": "status"})
        for m in reversed(msgs):
            if m.get("cmd") == "status":
                return Esp32Status(ok=bool(m.get("ok")), raw=m)
        return Esp32Status(ok=False, raw={"cmd": "status", "ok": False, "messages": msgs})
