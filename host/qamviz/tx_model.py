from __future__ import annotations
import numpy as np

# Modulations the host analysis chain can model. The 256-QAM firmware uses a
# different PRNG and Gray mapping, so treating it as 16-QAM (the old fallback)
# produced silently wrong references; reject it loudly until it is implemented.
SUPPORTED_MODULATIONS = ("qam16", "qam64")


def modulation_kind(modulation: str) -> str:
    """Normalize a modulation name, raising ValueError if it is unsupported."""
    m = str(modulation).lower()
    if m in SUPPORTED_MODULATIONS:
        return m
    raise ValueError(
        f"unsupported modulation {modulation!r}; supported: {', '.join(SUPPORTED_MODULATIONS)}"
    )


# Mirror firmware PRBS7 (firmware/esp32_qamgen/src/prbs.cpp)
class Prbs7:
    def __init__(self, seed: int = 42):
        self.reset(seed)

    def reset(self, seed: int = 42):
        self.state = seed & 0x7F
        if self.state == 0:
            self.state = 0x7F

    def next_bit(self) -> int:
        bit = ((self.state >> 6) ^ (self.state >> 5)) & 1
        self.state = ((self.state << 1) | bit) & 0x7F
        return bit

    def next_bits(self, n: int) -> int:
        v = 0
        for _ in range(n):
            v = (v << 1) | self.next_bit()
        return v


# PAM level tables indexed by the binary label g (mirrors esp32_qamgen
# qam_mapper.cpp). The level for a label is the natural level at index
# inv_gray(g), so the labels of adjacent levels differ by exactly one bit.
# This does not make every single-bit flip land on an adjacent level; that is
# impossible on a line and is not what Gray coding guarantees.
def _pam4_gray_to_level(g2: int) -> int:
    levels = [-3, -1, 3, 1]
    return levels[g2 & 0x3]


def _pam8_gray_to_level(g3: int) -> int:
    levels = [-7, -5, -1, -3, 7, 5, 1, 3]
    return levels[g3 & 0x7]


def qam16_symbol(bits4: int) -> complex:
    i_lvl = _pam4_gray_to_level((bits4 >> 2) & 0x3)
    q_lvl = _pam4_gray_to_level(bits4 & 0x3)
    return (i_lvl + 1j * q_lvl) / np.sqrt(10)


def qam64_symbol(bits6: int) -> complex:
    i_lvl = _pam8_gray_to_level((bits6 >> 3) & 0x7)
    q_lvl = _pam8_gray_to_level(bits6 & 0x7)
    return (i_lvl + 1j * q_lvl) / np.sqrt(42)


def training_bits(frame_pos: int, qam64: bool) -> int:
    if qam64:
        return (frame_pos * 11 + 7) & 0x3F
    return (frame_pos * 5 + 3) & 0x0F


def generate_symbols(
    modulation: str = "qam16", seed: int | None = 42, n_symbols: int = 1024, sps: int = 8
) -> np.ndarray:
    is64 = modulation_kind(modulation) == "qam64"
    prbs = Prbs7(42 if seed is None else seed)
    # The firmware transmits a cyclic DMA buffer of 1024/sps symbols
    # (32 training + PRBS continuing only across that buffer) that repeats
    # forever (dac_output.cpp build_buffer), so mirror that period here
    # instead of drawing fresh PRBS bits for every logical frame position.
    period = max(1, 1024 // sps)
    buf = np.empty(period, dtype=np.complex128)
    for i in range(period):
        if i < 32:
            bits = training_bits(i, is64)
        else:
            bits = prbs.next_bits(6 if is64 else 4)
        buf[i] = qam64_symbol(bits) if is64 else qam16_symbol(bits)
    # Tile the cyclic buffer: positions repeat every `period` symbols on air.
    return np.tile(buf, (n_symbols + period - 1) // period)[:n_symbols]


def training_sequence(modulation: str = "qam16", length: int = 32) -> np.ndarray:
    is64 = modulation_kind(modulation) == "qam64"
    out = np.empty(length, dtype=np.complex128)
    for i in range(length):
        bits = training_bits(i, is64)
        out[i] = qam64_symbol(bits) if is64 else qam16_symbol(bits)
    return out