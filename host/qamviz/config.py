from __future__ import annotations
from dataclasses import dataclass, asdict
import json
from pathlib import Path

from .tx_model import modulation_kind

@dataclass
class CaptureConfig:
    preset: str = "lab16qam"
    resource: str = "usb:0x1AB1:0x04CE"
    points: int = 1200
    sps: int = 8
    modulation: str = "qam16"
    symbol_rate: int = 20000
    seed: int = 42
    mode: str = "norm"
    shape: str = "rect"
    gain: float = 0.8
    rrc_beta: float = 0.35


def _configs_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "configs"


def get_preset(name: str) -> CaptureConfig:
    cfg_path = _configs_dir() / f"{name}.json"
    if not cfg_path.exists():
        available = sorted(p.stem for p in _configs_dir().glob("*.json")) if _configs_dir().exists() else []
        hint = f" Available: {', '.join(available)}" if available else ""
        raise SystemExit(f"error: unknown preset '{name}'.{hint}")
    try:
        data = json.loads(cfg_path.read_text())
    except Exception as e:
        raise SystemExit(f"error: failed to load preset '{name}' from {cfg_path}: {e}") from e
    for key in ("modulation", "symbol_rate", "sps"):
        if key not in data:
            raise SystemExit(f"error: preset '{name}' missing required field '{key}' in {cfg_path}")
    try:
        def _to_int(key, raw):
            # int() would silently accept booleans and truncate 8.9 to 8.
            if isinstance(raw, bool):
                raise ValueError(f"'{key}' must be an integer, got boolean {raw!r}")
            if isinstance(raw, float) and not raw.is_integer():
                raise ValueError(f"'{key}' must be an integer, got {raw!r}")
            return int(raw)

        symbol_rate = _to_int("symbol_rate", data["symbol_rate"])
        sps = _to_int("sps", data["sps"])
        points = _to_int("points", data.get("points", 1200))
        seed = _to_int("seed", data.get("seed", 42))
        gain = float(data.get("gain", 0.8))
        rrc_beta = float(data.get("rrc_beta", 0.35))
    except (TypeError, ValueError) as e:
        raise SystemExit(f"error: preset '{name}' has an invalid numeric field in {cfg_path}: {e}") from e

    def _check(key, value, ok, expected):
        if not ok:
            raise SystemExit(
                f"error: preset '{name}' invalid field '{key}'={value!r} in {cfg_path}: expected {expected}"
            )

    _check("sps", sps, sps >= 1, "sps >= 1")
    _check("symbol_rate", symbol_rate, symbol_rate > 0, "symbol_rate > 0")
    _check("points", points, points > 0, "points > 0")
    _check("gain", gain, 0.0 < gain <= 1.0, "0 < gain <= 1")
    _check("rrc_beta", rrc_beta, 0.0 <= rrc_beta < 1.0, "0 <= rrc_beta < 1")
    try:
        modulation_kind(str(data["modulation"]))
    except ValueError as e:
        raise SystemExit(f"error: preset '{name}' invalid field 'modulation': {e}") from e
    shape = str(data.get("shape", "rect")).lower()
    mode = str(data.get("mode", "norm")).lower()
    if shape not in ("rect", "rrc"):
        raise SystemExit(f"error: preset '{name}' invalid field 'shape'={shape!r}: expected rect or rrc")
    if mode not in ("norm", "raw"):
        raise SystemExit(f"error: preset '{name}' invalid field 'mode'={mode!r}: expected norm or raw")

    return CaptureConfig(
        preset=name,
        modulation=str(data["modulation"]),
        symbol_rate=symbol_rate,
        sps=sps,
        points=points,
        seed=seed,
        mode=mode,
        shape=shape,
        gain=gain,
        rrc_beta=rrc_beta,
    )

def to_dict(cfg: CaptureConfig) -> dict:
    return asdict(cfg)