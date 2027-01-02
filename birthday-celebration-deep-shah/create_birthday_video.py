"""
Celebratory Birthday Video Generator for Deep Shah.
Synthesizes polyphonic celebratory music ("Happy Birthday to You" + chimes + firework ambience)
and renders a 1080x1920 Full HD 30fps MP4 celebration video using Pillow, NumPy, OpenCV, SciPy, and FFmpeg.
"""

from __future__ import annotations

import argparse
import math
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont
from scipy.io import wavfile
from scipy.signal import butter, filtfilt

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

WIDTH = 1080
HEIGHT = 1920
FPS = 30
DURATION_SEC = 26.5
TOTAL_FRAMES = int(round(DURATION_SEC * FPS))
SAMPLE_RATE = 44100

DEFAULT_PHOTO = Path(
    r"C:\Users\naray\.gemini\antigravity\brain\bb1616f8-4246-4fe2-8d16-5a256250136b\.user_uploaded\media_1798699207655_c15a2997.jpg"
)
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "Deep_Shah_Birthday_Celebration.mp4"
SCRATCH_DIR = Path(
    r"C:\Users\naray\.gemini\antigravity\brain\bb1616f8-4246-4fe2-8d16-5a256250136b\scratch"
)

FONT_DIR = Path(r"C:\Windows\Fonts")
FONT_DISPLAY = str(FONT_DIR / "FELIXTI.TTF")      # Regal serif titling (uppercase)
FONT_SERIF_BOLD = str(FONT_DIR / "georgiab.ttf")   # Rich classic serif bold
FONT_SERIF_ITAL = str(FONT_DIR / "georgiai.ttf")   # Classic serif italic
FONT_SCRIPT = str(FONT_DIR / "Gabriola.ttf")       # Elegant calligraphic script
FONT_SANS_BOLD = str(FONT_DIR / "segoeuib.ttf")    # Clean modern sans bold
FONT_SANS_REG = str(FONT_DIR / "segoeui.ttf")      # Clean modern sans regular

# ---------------------------------------------------------------------------
# Math & Easing Helpers
# ---------------------------------------------------------------------------


def clamp01(x: float) -> float:
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)


def smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge1 <= edge0:
        return 1.0 if x >= edge1 else 0.0
    t = clamp01((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def ease_out_cubic(t: float) -> float:
    t = clamp01(t)
    return 1.0 - (1.0 - t) ** 3


def ease_out_back(t: float, s: float = 1.45) -> float:
    t = clamp01(t)
    t1 = t - 1.0
    return 1.0 + t1 * t1 * ((s + 1.0) * t1 + s)


def envelope(t: float, t_in0: float, t_in1: float, t_out0: float, t_out1: float) -> float:
    if t < t_in0 or t > t_out1:
        return 0.0
    a = smoothstep(t_in0, t_in1, t) if t_in1 > t_in0 else 1.0
    b = 1.0 - smoothstep(t_out0, t_out1, t) if t_out1 > t_out0 else 1.0
    return a * b


# ---------------------------------------------------------------------------
# Audio Synthesis ("Happy Birthday to You" + Warm Pad + Harp + Chimes)
# ---------------------------------------------------------------------------

NOTE_FREQS = {
    "F2": 87.31, "G2": 98.00, "A2": 110.00, "Bb2": 116.54, "B2": 123.47,
    "C3": 130.81, "D3": 146.83, "E3": 164.81, "F3": 174.61, "F#3": 185.00, "G3": 196.00,
    "A3": 220.00, "Bb3": 233.08, "B3": 246.94,
    "C4": 261.63, "D4": 293.66, "E4": 329.63, "F4": 349.23, "F#4": 369.99, "G4": 392.00,
    "A4": 440.00, "Bb4": 466.16, "B4": 493.88,
    "C5": 523.25, "D5": 587.33, "E5": 659.25, "F5": 698.46, "F#5": 739.99, "G5": 783.99,
    "A5": 880.00, "B5": 987.77, "C6": 1046.50, "D6": 1174.66, "E6": 1318.51, "G6": 1567.98,
}


def add_tone(
    buf: np.ndarray,
    start_sec: float,
    dur_sec: float,
    freq: float,
    amp: float,
    instrument: str = "epiano",
    pan: float = 0.0,
) -> None:
    """Render a warm, articulate polyphonic note directly into stereo float buffer."""
    i0 = max(0, int(start_sec * SAMPLE_RATE))
    tail = 0.45 if instrument == "epiano" else (1.1 if instrument in ("harp", "chime") else 0.45)
    n_samples = int((dur_sec + tail) * SAMPLE_RATE)
    i1 = min(len(buf), i0 + n_samples)
    if i1 <= i0:
        return
    n = i1 - i0
    t = np.arange(n, dtype=np.float32) / SAMPLE_RATE

    if instrument == "epiano":
        attack = np.minimum(1.0, t / 0.005)
        decay = np.exp(-t / max(0.55, dur_sec * 1.4))
        release = np.where(t > dur_sec, np.exp(-(t - dur_sec) / 0.075), 1.0)
        env = attack * decay * release
        # Crystal-clear felt piano / warm Rhodes lead voice
        sig = (
            1.00 * np.sin(2.0 * np.pi * freq * t)
            + 0.24 * np.sin(2.0 * np.pi * 2.0 * freq * t) * np.exp(-t * 3.2)
            + 0.06 * np.sin(2.0 * np.pi * 3.0 * freq * t) * np.exp(-t * 6.5)
        )
    elif instrument == "harp":
        attack = np.minimum(1.0, t / 0.008)
        release = np.where(t > dur_sec + 0.35, np.exp(-(t - (dur_sec + 0.35)) / 0.35), 1.0)
        env = attack * np.exp(-t / 1.05) * release
        sig = (
            1.00 * np.sin(2.0 * np.pi * freq * t)
            + 0.28 * np.sin(2.0 * np.pi * 2.0 * freq * t) * np.exp(-t * 3.2)
        )
    elif instrument == "chime":
        attack = np.minimum(1.0, t / 0.004)
        env = attack * np.exp(-t / 1.1)
        # Pure harmonic celesta sparkle (no inharmonic detuning)
        sig = (
            1.00 * np.sin(2.0 * np.pi * freq * t)
            + 0.22 * np.sin(2.0 * np.pi * 2.0 * freq * t) * np.exp(-t * 2.6)
        )
    elif instrument == "pad":
        att_len = min(0.35, dur_sec * 0.30)
        rel_len = 0.45
        attack = np.minimum(1.0, t / max(0.05, att_len))
        release = np.where(t > dur_sec, np.exp(-(t - dur_sec) / rel_len), 1.0)
        env = attack * release
        sig_l = 0.86 * np.sin(2.0 * np.pi * (freq * 0.999) * t) + 0.14 * np.sin(2.0 * np.pi * (2.0 * freq) * t)
        sig_r = 0.86 * np.sin(2.0 * np.pi * (freq * 1.001) * t) + 0.14 * np.sin(2.0 * np.pi * (2.0 * freq) * t)
        buf[i0:i1, 0] += amp * env * sig_l
        buf[i0:i1, 1] += amp * env * sig_r
        return
    else:  # bass
        attack = np.minimum(1.0, t / 0.025)
        release = np.where(t > dur_sec, np.exp(-(t - dur_sec) / 0.22), 1.0)
        env = attack * np.exp(-t / 1.6) * release
        sig = 0.88 * np.sin(2.0 * np.pi * freq * t) + 0.18 * np.sin(2.0 * np.pi * 2.0 * freq * t)

    angle = (pan + 1.0) * 0.25 * np.pi
    gl = math.cos(angle)
    gr = math.sin(angle)
    mono = amp * env * sig
    buf[i0:i1, 0] += mono * gl
    buf[i0:i1, 1] += mono * gr


def add_firework_sparkle(buf: np.ndarray, t_burst: float, pan: float = 0.0, seed: int = 1) -> None:
    """Synthesize a soft non-pitched firework thump + airy sparkle shimmer (never clashes with melody)."""
    rng = np.random.default_rng(seed)
    i0 = max(0, int(t_burst * SAMPLE_RATE))
    n = int(1.2 * SAMPLE_RATE)
    i1 = min(len(buf), i0 + n)
    if i1 <= i0:
        return
    m = i1 - i0
    t = np.arange(m, dtype=np.float32) / SAMPLE_RATE

    # Subtle low thump
    f_sweep = 95.0 * np.exp(-t * 14.0) + 42.0
    thump = 0.09 * np.sin(2.0 * np.pi * np.cumsum(f_sweep) / SAMPLE_RATE) * np.exp(-t * 12.0)

    # Soft filtered airy crackle shimmer
    noise = rng.standard_normal(m).astype(np.float32)
    b, a = butter(2, [2200 / (SAMPLE_RATE * 0.5), 7200 / (SAMPLE_RATE * 0.5)], btype="band")
    sparkle_noise = filtfilt(b, a, noise).astype(np.float32)
    sparkle_env = np.minimum(1.0, t / 0.015) * np.exp(-t * 3.4)
    crackle = 0.042 * sparkle_noise * sparkle_env

    angle = (pan + 1.0) * 0.25 * np.pi
    buf[i0:i1, 0] += (thump + crackle) * math.cos(angle)
    buf[i0:i1, 1] += (thump + crackle) * math.sin(angle)


def apply_stereo_reverb(buf: np.ndarray) -> np.ndarray:
    """Apply subtle, crisp room reverb without smearing melody articulation."""
    wet = np.zeros_like(buf)
    taps = [
        (0.029, 0.20, 0.12),
        (0.047, 0.12, 0.18),
        (0.071, 0.12, 0.08),
        (0.109, 0.07, 0.09),
        (0.157, 0.05, 0.04),
    ]
    for delay_s, g_l, g_r in taps:
        d = int(delay_s * SAMPLE_RATE)
        if d < len(buf):
            wet[d:, 0] += buf[:-d, 0] * g_l + buf[:-d, 1] * (g_r * 0.4)
            wet[d:, 1] += buf[:-d, 1] * g_r + buf[:-d, 0] * (g_l * 0.4)
    b, a = butter(2, 3600.0 / (SAMPLE_RATE * 0.5), btype="low")
    wet[:, 0] = filtfilt(b, a, wet[:, 0])
    wet[:, 1] = filtfilt(b, a, wet[:, 1])
    return 0.90 * buf + 0.16 * wet


def build_soundtrack(wav_path: Path, firework_times: list[tuple[float, float]]) -> None:
    """
    Generate full 26.5s celebratory soundtrack in C Major (3/4 waltz meter)
    with unmistakable 'Happy Birthday to You' lead melody + clean harmony.
    """
    total_samples = int(DURATION_SEC * SAMPLE_RATE)
    buf = np.zeros((total_samples, 2), dtype=np.float32)

    beat = 0.65  # ~92.3 BPM: warm, natural celebratory tempo

    # 1. Clean Opening Harp Flourish in C Major (0.0s .. 2.8s, resolves cleanly before melody)
    intro_arp = ["C3", "E3", "G3", "C4", "E4", "G4", "C5"]
    for i, n in enumerate(intro_arp):
        add_tone(buf, 0.25 + i * 0.22, 0.9, NOTE_FREQS[n], 0.075, "harp", pan=-0.45 + i * 0.15)
    for n in ("C3", "E3", "G3"):
        add_tone(buf, 0.25, 2.2, NOTE_FREQS[n], 0.036, "pad")

    # 2. Exact "Happy Birthday to You" in C Major (3/4 time)
    #    Bars 1-8 span beats 1.0..25.0 with pickup on beat 0.0 ("Hap-py")
    def schedule_chorus(t0: float) -> float:
        melody = [
            # "Hap-py Birth-day to you"
            (0.00, 0.60, "G4"), (0.67, 0.28, "G4"),
            (1.00, 0.90, "A4"), (2.00, 0.90, "G4"), (3.00, 0.90, "C5"),
            (4.00, 1.75, "B4"),
            # "Hap-py Birth-day to you"
            (6.00, 0.60, "G4"), (6.67, 0.28, "G4"),
            (7.00, 0.90, "A4"), (8.00, 0.90, "G4"), (9.00, 0.90, "D5"),
            (10.00, 1.75, "C5"),
            # "Hap-py Birth-day, dear Deep Shah"
            (12.00, 0.60, "G4"), (12.67, 0.28, "G4"),
            (13.00, 0.90, "G5"), (14.00, 0.90, "E5"), (15.00, 0.90, "C5"),
            (16.00, 0.90, "B4"), (17.00, 0.92, "A4"),
            # "Hap-py Birth-day to you!"
            (18.00, 0.60, "F5"), (18.67, 0.28, "F5"),
            (19.00, 0.90, "E5"), (20.00, 0.90, "C5"), (21.00, 0.90, "D5"),
            (22.00, 2.75, "C5"),
        ]
        # Accompaniment voices kept strictly in C3..E4 (below melody) so lead stays crystal clear
        chords = [
            (1.0, 3.0, "C3", ["C3", "E3", "G3"], ["C3", "G3", "E4"]),
            (4.0, 3.0, "G2", ["B2", "D3", "F3", "G3"], ["G3", "D4", "B3"]),
            (7.0, 3.0, "G2", ["B2", "D3", "F3", "G3"], ["G3", "D4", "F4"]),
            (10.0, 3.0, "C3", ["C3", "E3", "G3"], ["C3", "G3", "E4"]),
            (13.0, 3.0, "C3", ["C3", "E3", "G3"], ["C3", "G3", "E4"]),
            (16.0, 3.0, "F2", ["F3", "A3", "C4"], ["F3", "C4", "A3"]),
            (19.0, 2.0, "G2", ["C3", "E3", "G3"], ["C3", "G3", "E4"]),
            (21.0, 1.0, "G2", ["B2", "D3", "F3"], ["G3", "D4"]),
            (22.0, 3.0, "C3", ["C3", "E3", "G3"], ["C3", "G3", "E4"]),
        ]

        for b_off, b_dur, n in melody:
            t_note = t0 + b_off * beat
            d_note = b_dur * beat
            # Prominent, crisp lead piano + soft octave celesta shimmer on longer downbeats
            add_tone(buf, t_note, d_note, NOTE_FREQS[n], 0.24, "epiano", pan=-0.04)
            if b_dur >= 0.88:
                add_tone(buf, t_note, d_note, NOTE_FREQS[n] * 2.0, 0.028, "chime", pan=0.14)

        for b_off, b_dur, bass_n, pad_ns, arp_ns in chords:
            t_ch = t0 + b_off * beat
            d_ch = b_dur * beat
            add_tone(buf, t_ch, d_ch, NOTE_FREQS[bass_n], 0.095, "bass", pan=0.0)
            for pn in pad_ns:
                add_tone(buf, t_ch, d_ch, NOTE_FREQS[pn], 0.024, "pad")
            for j, an in enumerate(arp_ns):
                add_tone(
                    buf,
                    t_ch + j * beat,
                    beat * 0.85,
                    NOTE_FREQS[an],
                    0.042,
                    "harp",
                    pan=0.30 if j % 2 == 0 else -0.30,
                )
        return t0 + 25.0 * beat

    # Main Chorus starts with pickup at t = 3.35s so Beat 1 ("Birth-day") lands at t = 4.00s
    schedule_chorus(3.35)  # finishes at t = 19.60s

    # 3. Joyful Finale Reprise ("Hap-py Birth-day to you!" + Cmaj9 cadence, 20.60s .. 26.50s)
    t_rep = 20.60
    finale_melody = [
        (0.00, 0.60, "F5"), (0.67, 0.28, "F5"),
        (1.00, 0.90, "E5"), (2.00, 0.90, "C5"), (3.00, 0.90, "D5"),
        (4.00, 3.40, "C5"),
    ]
    finale_chords = [
        (0.0, 1.0, "F2", ["F3", "A3", "C4"]),
        (1.0, 2.0, "G2", ["C3", "E3", "G3"]),
        (3.0, 1.0, "G2", ["B2", "D3", "F3"]),
        (4.0, 4.2, "C3", ["C3", "E3", "G3", "D4"]),
    ]
    for b_off, b_dur, n in finale_melody:
        t_note = t_rep + b_off * beat
        d_note = b_dur * beat
        add_tone(buf, t_note, d_note, NOTE_FREQS[n], 0.23, "epiano", pan=-0.04)
        add_tone(buf, t_note, d_note, NOTE_FREQS[n] * 2.0, 0.036, "chime", pan=0.14)
    for b_off, b_dur, bass_n, pad_ns in finale_chords:
        t_ch = t_rep + b_off * beat
        d_ch = b_dur * beat
        add_tone(buf, t_ch, d_ch, NOTE_FREQS[bass_n], 0.10, "bass")
        for pn in pad_ns:
            add_tone(buf, t_ch, d_ch, NOTE_FREQS[pn], 0.026, "pad")

    # Gentle final Cmaj9 harp shimmer right after the last melody note settles
    for idx, n in enumerate(["C4", "E4", "G4", "B4", "D5", "G5", "C6"]):
        add_tone(
            buf,
            t_rep + 4.2 * beat + idx * 0.17,
            1.8,
            NOTE_FREQS[n],
            0.045,
            "chime",
            pan=-0.45 + idx * 0.15,
        )

    # Synced soft firework sound accents
    for idx, (t_fw, pan_fw) in enumerate(firework_times):
        add_firework_sparkle(buf, t_fw, pan=pan_fw, seed=100 + idx)

    # Crisp subtle reverb + smooth fade-in/fade-out + soft limiter
    buf = apply_stereo_reverb(buf)
    fade_out_n = int(1.6 * SAMPLE_RATE)
    buf[-fade_out_n:, :] *= np.linspace(1.0, 0.0, fade_out_n, dtype=np.float32)[:, None]
    fade_in_n = int(0.15 * SAMPLE_RATE)
    buf[:fade_in_n, :] *= np.linspace(0.0, 1.0, fade_in_n, dtype=np.float32)[:, None]

    peak = float(np.max(np.abs(buf)))
    if peak > 0.0:
        buf = buf * (0.86 / max(peak, 0.86))
    buf = np.tanh(buf * 1.15) * 0.90

    pcm16 = (np.clip(buf, -1.0, 1.0) * 32767.0).astype(np.int16)
    wavfile.write(str(wav_path), SAMPLE_RATE, pcm16)


# ---------------------------------------------------------------------------
# Visual Sprite & Typography Builders
# ---------------------------------------------------------------------------


def make_glow_sprite(size: int, color_rgb: tuple[int, int, int], core_sharpness: float = 2.6) -> np.ndarray:
    """Create an RGB float32 additive glow sprite centered in (size, size)."""
    half = (size - 1) * 0.5
    y, x = np.mgrid[0:size, 0:size].astype(np.float32)
    r = np.sqrt((x - half) ** 2 + (y - half) ** 2) / max(1.0, half)
    halo = np.exp(-3.4 * r * r) * (1.0 - np.clip(r, 0.0, 1.0)) ** 0.6
    core = np.exp(-core_sharpness * 4.5 * r * r)
    intensity = np.clip(0.55 * halo + 0.85 * core, 0.0, 1.0)
    col = np.array(color_rgb, dtype=np.float32) / 255.0
    sprite = intensity[:, :, None] * col[None, None, :]
    return sprite


def stamp_additive(canvas: np.ndarray, sprite: np.ndarray, cx: float, cy: float, gain: float = 1.0) -> None:
    """Additively stamp a float32 RGB sprite centered at (cx, cy) onto float32 RGB canvas."""
    if gain <= 0.002:
        return
    sh, sw, _ = sprite.shape
    x0 = int(round(cx - sw * 0.5))
    y0 = int(round(cy - sh * 0.5))
    x1 = x0 + sw
    y1 = y0 + sh

    cx0 = max(0, x0)
    cy0 = max(0, y0)
    cx1 = min(WIDTH, x1)
    cy1 = min(HEIGHT, y1)
    if cx1 <= cx0 or cy1 <= cy0:
        return

    sx0 = cx0 - x0
    sy0 = cy0 - y0
    sx1 = sx0 + (cx1 - cx0)
    sy1 = sy0 + (cy1 - cy0)
    canvas[cy0:cy1, cx0:cx1] += sprite[sy0:sy1, sx0:sx1] * gain


def stamp_rgba(canvas: np.ndarray, sprite_rgba: np.ndarray, cx: float, cy: float, opacity: float = 1.0) -> None:
    """Alpha-blend an RGBA float32 [0..1] sprite centered at (cx, cy) onto float32 RGB canvas."""
    if opacity <= 0.002:
        return
    sh, sw, _ = sprite_rgba.shape
    x0 = int(round(cx - sw * 0.5))
    y0 = int(round(cy - sh * 0.5))
    x1 = x0 + sw
    y1 = y0 + sh

    cx0 = max(0, x0)
    cy0 = max(0, y0)
    cx1 = min(WIDTH, x1)
    cy1 = min(HEIGHT, y1)
    if cx1 <= cx0 or cy1 <= cy0:
        return

    sx0 = cx0 - x0
    sy0 = cy0 - y0
    sx1 = sx0 + (cx1 - cx0)
    sy1 = sy0 + (cy1 - cy0)

    patch = sprite_rgba[sy0:sy1, sx0:sx1]
    a = patch[:, :, 3:4] * opacity
    canvas[cy0:cy1, cx0:cx1] = canvas[cy0:cy1, cx0:cx1] * (1.0 - a) + patch[:, :, :3] * a


def build_backdrop() -> np.ndarray:
    """Create rich midnight-navy, royal-indigo, and warm champagne nebula backdrop (float32 0..1)."""
    y = np.linspace(0.0, 1.0, HEIGHT, dtype=np.float32)[:, None]
    x = np.linspace(0.0, 1.0, WIDTH, dtype=np.float32)[None, :]

    # Deep royal midnight base gradient
    r = 0.03 + 0.04 * np.sin(y * math.pi)
    g = 0.04 + 0.05 * np.sin(y * math.pi)
    b = 0.11 + 0.09 * (1.0 - abs(y - 0.45) * 1.4)

    # Warm golden radial nebula aura near upper-center stage
    dx = (x - 0.50) * 1.0
    dy = (y - 0.42) * 1.65
    dist2 = dx * dx + dy * dy
    gold_aura = np.exp(-3.2 * dist2)
    rose_aura = np.exp(-4.5 * ((x - 0.25) ** 2 + ((y - 0.68) * 1.4) ** 2))
    sapphire_aura = np.exp(-3.8 * ((x - 0.80) ** 2 + ((y - 0.26) * 1.4) ** 2))

    r = r + 0.22 * gold_aura + 0.10 * rose_aura + 0.03 * sapphire_aura
    g = g + 0.15 * gold_aura + 0.04 * rose_aura + 0.07 * sapphire_aura
    b = b + 0.06 * gold_aura + 0.08 * rose_aura + 0.18 * sapphire_aura

    # Subtle outer vignette
    vx = (x - 0.5) * 2.0
    vy = (y - 0.5) * 2.0
    vig = 1.0 - 0.38 * np.clip((vx * vx + vy * vy) * 0.5, 0.0, 1.0) ** 1.6

    bg = np.stack([r * vig, g * vig, b * vig], axis=-1)
    return np.clip(bg, 0.0, 1.0).astype(np.float32)


def render_metallic_text_sprite(
    lines: list[str],
    font_path: str,
    font_size: int,
    palette: str = "gold",
    letter_spacing: int = 0,
    line_gap: int = 16,
    glow_strength: float = 0.42,
) -> np.ndarray:
    """Render anti-aliased multi-line text with metallic gradient, drop shadow, and outer glow as float32 RGBA."""
    font = ImageFont.truetype(font_path, font_size)
    pad = 54
    tmp_draw = ImageDraw.Draw(Image.new("L", (10, 10)))

    line_sizes: list[tuple[int, int]] = []
    for line in lines:
        if letter_spacing == 0:
            bbox = tmp_draw.textbbox((0, 0), line, font=font)
            w = bbox[2] - bbox[0]
            h = bbox[3] - bbox[1]
        else:
            w = sum(tmp_draw.textlength(ch, font=font) for ch in line) + max(0, len(line) - 1) * letter_spacing
            bbox = tmp_draw.textbbox((0, 0), line, font=font)
            h = bbox[3] - bbox[1]
        line_sizes.append((int(math.ceil(w)), int(math.ceil(h))))

    total_w = max(w for w, _ in line_sizes) + pad * 2
    total_h = sum(h for _, h in line_sizes) + line_gap * max(0, len(lines) - 1) + pad * 2

    mask = Image.new("L", (total_w, total_h), 0)
    mdraw = ImageDraw.Draw(mask)
    cy = pad
    for idx, line in enumerate(lines):
        lw, lh = line_sizes[idx]
        cx = (total_w - lw) * 0.5
        if letter_spacing == 0:
            bbox = mdraw.textbbox((0, 0), line, font=font)
            mdraw.text((cx - bbox[0], cy - bbox[1]), line, fill=255, font=font)
        else:
            cur_x = cx
            bbox_ref = mdraw.textbbox((0, 0), line, font=font)
            for ch in line:
                mdraw.text((cur_x, cy - bbox_ref[1]), ch, fill=255, font=font)
                cur_x += mdraw.textlength(ch, font=font) + letter_spacing
        cy += lh + line_gap

    # Build metallic gradient fill
    y_grad = np.linspace(0.0, 1.0, total_h, dtype=np.float32)[:, None]
    x_grad = np.linspace(0.0, 1.0, total_w, dtype=np.float32)[None, :]
    diag = np.clip(0.75 * y_grad + 0.25 * x_grad, 0.0, 1.0)

    if palette == "gold":
        stops = [
            (0.00, (255, 246, 206)),
            (0.28, (248, 212, 108)),
            (0.52, (255, 248, 215)),
            (0.76, (218, 158, 42)),
            (1.00, (250, 216, 120)),
        ]
    elif palette == "champagne":
        stops = [
            (0.00, (255, 251, 240)),
            (0.50, (248, 228, 178)),
            (1.00, (226, 192, 118)),
        ]
    else:  # ivory
        stops = [
            (0.00, (255, 253, 248)),
            (0.55, (244, 242, 248)),
            (1.00, (220, 226, 242)),
        ]

    fill_rgb = np.zeros((total_h, total_w, 3), dtype=np.float32)
    for k in range(len(stops) - 1):
        s0, c0 = stops[k]
        s1, c1 = stops[k + 1]
        in_seg = (diag >= s0) & (diag <= s1 if k == len(stops) - 2 else diag < s1)
        t_seg = np.clip((diag - s0) / max(1e-5, s1 - s0), 0.0, 1.0)
        for ch_i in range(3):
            val = (c0[ch_i] * (1.0 - t_seg) + c1[ch_i] * t_seg) / 255.0
            fill_rgb[:, :, ch_i] = np.where(in_seg, val, fill_rgb[:, :, ch_i])

    # Drop shadow + outer warm gold bloom
    shadow_img = mask.filter(ImageFilter.GaussianBlur(radius=9))
    shadow_shifted = Image.new("L", (total_w, total_h), 0)
    shadow_shifted.paste(shadow_img, (0, 6))
    glow_img = mask.filter(ImageFilter.GaussianBlur(radius=18))

    a_text = np.asarray(mask, dtype=np.float32) / 255.0
    a_shad = (np.asarray(shadow_shifted, dtype=np.float32) / 255.0) * 0.78
    a_glow = (np.asarray(glow_img, dtype=np.float32) / 255.0) * glow_strength

    glow_col = np.array([1.0, 0.78, 0.28], dtype=np.float32) if palette != "ivory" else np.array([0.85, 0.88, 1.0], dtype=np.float32)

    out = np.zeros((total_h, total_w, 4), dtype=np.float32)
    # Composite shadow (black) -> glow (gold) -> text fill
    out[:, :, :3] = glow_col[None, None, :] * a_glow[:, :, None]
    out[:, :, 3] = np.clip(a_shad + a_glow * 0.7, 0.0, 1.0)

    # Layer crisp text over shadow/glow
    out[:, :, :3] = out[:, :, :3] * (1.0 - a_text[:, :, None]) + fill_rgb * a_text[:, :, None]
    out[:, :, 3] = np.clip(out[:, :, 3] * (1.0 - a_text) + a_text, 0.0, 1.0)

    # Tightly crop transparent border
    nz = np.argwhere(out[:, :, 3] > 0.005)
    if len(nz) > 0:
        y0, x0 = nz.min(axis=0)
        y1, x1 = nz.max(axis=0) + 1
        out = out[y0:y1, x0:x1]
    return out


def prepare_portrait_crops(photo_path: Path) -> tuple[np.ndarray, np.ndarray]:
    """
    Load user photo, enhance studio lighting gently, and prepare two clean crops:
    - hero_rgb: upper-to-belt proud uniform framing (excludes bottom-right chair/bag)
    - closeup_rgb: chest-up warm smile portrait framing
    """
    im = Image.open(photo_path).convert("RGB")
    # Gentle studio color polish while faithfully preserving likeness
    im = ImageEnhance.Contrast(im).enhance(1.06)
    im = ImageEnhance.Color(im).enhance(1.05)
    im = ImageEnhance.Sharpness(im).enhance(1.12)
    w, h = im.size  # 964 x 1280

    # Warm gold-balanced subtle highlight polish
    arr = np.asarray(im, dtype=np.float32) / 255.0
    arr[:, :, 0] = np.clip(arr[:, :, 0] * 1.02, 0.0, 1.0)
    arr[:, :, 1] = np.clip(arr[:, :, 1] * 1.01, 0.0, 1.0)
    im_polished = Image.fromarray((arr * 255).astype(np.uint8))

    # Hero crop: x=[165..805], y=[195..985] -> 640 x 790
    hero = im_polished.crop((int(w * 0.171), int(h * 0.152), int(w * 0.835), int(h * 0.770)))
    # Close-up crop: x=[215..755], y=[205..795] -> 540 x 590
    closeup = im_polished.crop((int(w * 0.223), int(h * 0.160), int(w * 0.783), int(h * 0.621)))

    hero_np = np.asarray(hero, dtype=np.float32) / 255.0
    close_np = np.asarray(closeup, dtype=np.float32) / 255.0
    return hero_np, close_np


def build_rounded_frame_assets(
    box_w: int,
    box_h: int,
    radius: int,
    arch_top: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Create (inner_mask_float32, gold_bezel_rgba, shadow_rgba) for luxury portrait framing.
    """
    pad = 44
    fw, fh = box_w + pad * 2, box_h + pad * 2

    # Inner rounded/arch mask drawn at 2x supersampling for silky anti-aliased edges
    s = 2
    inner_hi = Image.new("L", (fw * s, fh * s), 0)
    idraw = ImageDraw.Draw(inner_hi)
    p = pad * s
    bw = box_w * s
    bh = box_h * s
    rad = radius * s
    if arch_top:
        idraw.pieslice([p, p, p + bw, p + bw], 180, 360, fill=255)
        idraw.rounded_rectangle([p, p + bw // 2 - rad, p + bw, p + bh], radius=rad, fill=255)
        idraw.rectangle([p, p + bw // 2 - rad, p + bw, p + bw // 2 + 4], fill=255)
    else:
        idraw.rounded_rectangle([p, p, p + bw, p + bh], radius=rad, fill=255)

    inner_1x = inner_hi.resize((fw, fh), Image.Resampling.LANCZOS)
    inner_np = np.asarray(inner_1x, dtype=np.uint8)
    inner_mask = np.asarray(inner_1x.filter(ImageFilter.GaussianBlur(radius=1.2)), dtype=np.float32) / 255.0

    # Exact geometric drop shadow from dilated inner mask
    shad_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
    shad_base = cv2.dilate(inner_np, shad_k)
    shad_shift = np.zeros_like(shad_base)
    shad_shift[12:, :] = shad_base[:-12, :]
    shad_blur = Image.fromarray(shad_shift).filter(ImageFilter.GaussianBlur(radius=18))
    shadow_rgba = np.zeros((fh, fw, 4), dtype=np.float32)
    shadow_rgba[:, :, 3] = (np.asarray(shad_blur, dtype=np.float32) / 255.0) * 0.85

    # Exact dual-ring metallic gold bezel derived from inner silhouette
    def ring_band(r_in: int, r_out: int) -> np.ndarray:
        k_out = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (r_out * 2 + 1, r_out * 2 + 1))
        k_in = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (r_in * 2 + 1, r_in * 2 + 1))
        d_out = cv2.dilate(inner_np, k_out).astype(np.float32) / 255.0
        d_in = cv2.dilate(inner_np, k_in).astype(np.float32) / 255.0
        return np.clip(d_out - d_in, 0.0, 1.0)

    ring_main = ring_band(1, 8)
    ring_hair = ring_band(15, 18) * 0.72
    b_alpha = np.clip(ring_main + ring_hair, 0.0, 1.0)

    # Corner diamond accents on rectangular frames
    if not arch_top:
        acc = Image.new("L", (fw, fh), 0)
        adraw = ImageDraw.Draw(acc)
        for cx_d, cy_d in [
            (pad - 15, pad - 15),
            (pad + box_w + 15, pad - 15),
            (pad - 15, pad + box_h + 15),
            (pad + box_w + 15, pad + box_h + 15),
        ]:
            adraw.polygon([(cx_d, cy_d - 8), (cx_d + 8, cy_d), (cx_d, cy_d + 8), (cx_d - 8, cy_d)], fill=235)
        b_alpha = np.clip(b_alpha + np.asarray(acc, dtype=np.float32) / 255.0, 0.0, 1.0)
    yg = np.linspace(0.0, 1.0, fh, dtype=np.float32)[:, None]
    xg = np.linspace(0.0, 1.0, fw, dtype=np.float32)[None, :]
    wave = 0.5 + 0.5 * np.sin((xg * 2.2 + yg * 1.8) * math.pi)
    bezel_rgba = np.zeros((fh, fw, 4), dtype=np.float32)
    bezel_rgba[:, :, 0] = 0.88 + 0.12 * wave
    bezel_rgba[:, :, 1] = 0.66 + 0.24 * wave
    bezel_rgba[:, :, 2] = 0.20 + 0.42 * wave
    bezel_rgba[:, :, 3] = b_alpha

    return inner_mask, bezel_rgba, shadow_rgba


_CARD_GRID_CACHE: dict[tuple[int, int], tuple[np.ndarray, np.ndarray]] = {}


def composite_portrait_card(
    canvas: np.ndarray,
    photo_rgb: np.ndarray,
    inner_mask: np.ndarray,
    bezel_rgba: np.ndarray,
    shadow_rgba: np.ndarray,
    cx: float,
    cy: float,
    zoom: float,
    opacity: float,
    sweep_phase: float = -1.0,
) -> None:
    """Render Ken-Burns zoomed portrait inside luxury metallic gold frame with subtle sheen sweep."""
    if opacity <= 0.005:
        return
    fh, fw, _ = bezel_rgba.shape
    pad = 44
    box_w = fw - pad * 2
    box_h = fh - pad * 2

    ph, pw, _ = photo_rgb.shape
    # Fit photo cleanly to fill box_w x box_h with zoom
    base_scale = max(box_w / pw, box_h / ph) * zoom
    crop_w = box_w / base_scale
    crop_h = box_h / base_scale
    sx0 = (pw - crop_w) * 0.5
    sy0 = (ph - crop_h) * 0.42  # bias slightly upward to preserve generous headroom
    M = np.array([[base_scale, 0.0, pad - sx0 * base_scale], [0.0, base_scale, pad - sy0 * base_scale]], dtype=np.float32)
    warped = cv2.warpAffine(photo_rgb, M, (fw, fh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)

    grid = _CARD_GRID_CACHE.get((fh, fw))
    if grid is None:
        yy = np.linspace(-1.0, 1.0, fh, dtype=np.float32)[:, None]
        xx = np.linspace(-1.0, 1.0, fw, dtype=np.float32)[None, :]
        inner_vig = (1.0 - 0.16 * np.clip(xx * xx + yy * yy - 0.45, 0.0, 1.2))[:, :, None]
        diag = (xx * 0.7 + yy * 0.5) * 0.5 + 0.5
        grid = (inner_vig, diag)
        _CARD_GRID_CACHE[(fh, fw)] = grid
    inner_vig, diag = grid

    warped = warped * inner_vig

    # Optional diagonal glossy light sweep across card
    if 0.0 <= sweep_phase <= 1.2:
        band_pos = sweep_phase * 1.4 - 0.2
        sheen = np.exp(-((diag - band_pos) / 0.075) ** 2) * 0.24
        warped = np.clip(warped + sheen[:, :, None] * np.array([1.0, 0.94, 0.78], dtype=np.float32), 0.0, 1.0)

    # Assemble single card RGBA: shadow + masked portrait + bezel
    card = np.zeros((fh, fw, 4), dtype=np.float32)
    # Shadow
    card[:, :, :3] = 0.0
    card[:, :, 3] = shadow_rgba[:, :, 3]

    # Portrait over shadow
    im_a = inner_mask[:, :, None]
    card[:, :, :3] = card[:, :, :3] * (1.0 - im_a) + warped * im_a
    card[:, :, 3] = np.clip(card[:, :, 3] * (1.0 - inner_mask) + inner_mask, 0.0, 1.0)

    # Gold bezel over portrait edge
    ba = bezel_rgba[:, :, 3:4]
    if 0.0 <= sweep_phase <= 1.2:
        band_pos = sweep_phase * 1.4 - 0.2
        b_sheen = np.exp(-((diag - band_pos) / 0.08) ** 2) * 0.35
        bezel_col = np.clip(bezel_rgba[:, :, :3] + b_sheen[:, :, None], 0.0, 1.0)
    else:
        bezel_col = bezel_rgba[:, :, :3]

    card[:, :, :3] = card[:, :, :3] * (1.0 - ba) + bezel_col * ba
    card[:, :, 3] = np.clip(card[:, :, 3] * (1.0 - bezel_rgba[:, :, 3]) + bezel_rgba[:, :, 3], 0.0, 1.0)

    stamp_rgba(canvas, card, cx, cy, opacity=opacity)


def build_cake_illustration(scale_px: int = 360) -> tuple[np.ndarray, list[tuple[int, int]]]:
    """
    Build a high-resolution 3x supersampled minimalist royal celebration cake icon (RGBA float32)
    and return (cake_rgba, candle_tip_offsets_relative_to_center).
    """
    s = 3
    w, h = scale_px * s, int(scale_px * 0.92) * s
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    cx = w // 2
    base_y = int(h * 0.84)

    # Cake pedestal stand in champagne gold
    d.rounded_rectangle([cx - 125 * s, base_y, cx + 125 * s, base_y + 12 * s], radius=6 * s, fill=(240, 200, 96, 255))
    d.rectangle([cx - 22 * s, base_y + 10 * s, cx + 22 * s, base_y + 34 * s], fill=(205, 158, 56, 255))
    d.rounded_rectangle([cx - 65 * s, base_y + 30 * s, cx + 65 * s, base_y + 42 * s], radius=5 * s, fill=(245, 210, 112, 255))

    # Tier 1 (bottom): Deep warm ivory-cream with gold trim
    t1_w, t1_h = 216 * s, 68 * s
    t1_top = base_y - t1_h
    d.rounded_rectangle([cx - t1_w // 2, t1_top, cx + t1_w // 2, base_y], radius=14 * s, fill=(252, 244, 224, 255))
    d.rectangle([cx - t1_w // 2, base_y - 10 * s, cx + t1_w // 2, base_y], fill=(224, 174, 62, 255))
    # Icing scallops
    for ix in range(-90, 95, 30):
        d.ellipse([cx + (ix - 15) * s, t1_top - 4 * s, cx + (ix + 15) * s, t1_top + 22 * s], fill=(248, 205, 92, 255))

    # Tier 2 (middle): Royal champagne gold-cream
    t2_w, t2_h = 156 * s, 58 * s
    t2_top = t1_top - t2_h
    d.rounded_rectangle([cx - t2_w // 2, t2_top, cx + t2_w // 2, t1_top + 2 * s], radius=12 * s, fill=(255, 249, 234, 255))
    d.rectangle([cx - t2_w // 2, t1_top - 8 * s, cx + t2_w // 2, t1_top + 2 * s], fill=(224, 174, 62, 255))
    for ix in range(-60, 65, 30):
        d.ellipse([cx + (ix - 15) * s, t2_top - 3 * s, cx + (ix + 15) * s, t2_top + 18 * s], fill=(238, 130, 128, 255))

    # Tier 3 (top)
    t3_w, t3_h = 100 * s, 46 * s
    t3_top = t2_top - t3_h
    d.rounded_rectangle([cx - t3_w // 2, t3_top, cx + t3_w // 2, t2_top + 2 * s], radius=10 * s, fill=(252, 244, 224, 255))
    for ix in range(-36, 40, 24):
        d.ellipse([cx + (ix - 12) * s, t3_top - 3 * s, cx + (ix + 12) * s, t3_top + 14 * s], fill=(246, 202, 92, 255))

    # Three slender golden candles
    candle_xs = [-28 * s, 0, 28 * s]
    candle_tips: list[tuple[int, int]] = []
    for kx in candle_xs:
        c_top = t3_top - 38 * s
        d.rounded_rectangle([cx + kx - 5 * s, c_top, cx + kx + 5 * s, t3_top + 2 * s], radius=3 * s, fill=(248, 212, 108, 255))
        d.line([(cx + kx, c_top - 6 * s), (cx + kx, c_top)], fill=(80, 50, 30, 255), width=2 * s)
        candle_tips.append((int(kx / s), int((c_top - 14 * s - h * 0.5) / s)))

    down = img.resize((scale_px, int(scale_px * 0.92)), Image.Resampling.LANCZOS)
    cake_rgba = np.asarray(down, dtype=np.float32) / 255.0
    return cake_rgba, candle_tips


def build_ornamental_divider(width_px: int = 620) -> np.ndarray:
    """Create a sleek metallic champagne-gold horizontal filigree divider sprite (RGBA float32)."""
    s = 2
    w, h = width_px * s, 32 * s
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cy = h // 2
    cx = w // 2
    # Tapered line via alpha gradient
    d.line([(20 * s, cy), (cx - 22 * s, cy)], fill=(246, 210, 112, 220), width=3 * s)
    d.line([(cx + 22 * s, cy), (w - 20 * s, cy)], fill=(246, 210, 112, 220), width=3 * s)
    # Center diamond star
    d.polygon([(cx, cy - 11 * s), (cx + 11 * s, cy), (cx, cy + 11 * s), (cx - 11 * s, cy)], fill=(255, 236, 170, 255))
    d.polygon([(cx - 30 * s, cy - 5 * s), (cx - 22 * s, cy), (cx - 30 * s, cy + 5 * s), (cx - 38 * s, cy)], fill=(242, 198, 92, 230))
    d.polygon([(cx + 30 * s, cy - 5 * s), (cx + 38 * s, cy), (cx + 30 * s, cy + 5 * s), (cx + 22 * s, cy)], fill=(242, 198, 92, 230))

    down = img.resize((width_px, 32), Image.Resampling.LANCZOS)
    arr = np.asarray(down, dtype=np.float32) / 255.0
    # Fade ends smoothly
    edge = np.maximum(0.0, np.sin(np.linspace(0.0, math.pi, width_px, dtype=np.float32))) ** 0.45
    arr[:, :, 3] *= edge[None, :]
    return arr


# ---------------------------------------------------------------------------
# Procedural Celebration Particles (Fireworks, Confetti, Embers, Bokeh)
# ---------------------------------------------------------------------------


@dataclass
class FireworkBurst:
    t_launch: float
    t_burst: float
    x: float
    y: float
    launch_x: float
    color_a: tuple[int, int, int]
    color_b: tuple[int, int, int]
    angles: np.ndarray
    speeds: np.ndarray
    use_b: np.ndarray
    twinkle_phase: np.ndarray
    n_sparks: int


def generate_fireworks(seed: int = 2026) -> list[FireworkBurst]:
    rng = np.random.default_rng(seed)
    # Choreographed bursts across acts (Act 1 spark, Act 2 celebration, Act 4 cake, Act 5 grand finale)
    schedule = [
        (3.25, 3.85, 240, 390, (255, 218, 110), (255, 248, 215)),
        (3.60, 4.20, 840, 360, (255, 165, 110), (255, 235, 175)),
        (7.55, 8.15, 210, 340, (255, 210, 95), (150, 200, 255)),
        (11.10, 11.75, 860, 410, (255, 125, 155), (255, 224, 130)),
        (16.90, 17.55, 230, 320, (255, 222, 120), (255, 170, 90)),
        (17.30, 17.95, 850, 310, (140, 205, 255), (255, 240, 180)),
        (19.90, 20.55, 540, 260, (255, 215, 100), (255, 135, 160)),
        # Grand Finale salvo
        (21.45, 22.05, 240, 330, (255, 220, 115), (255, 250, 220)),
        (21.75, 22.35, 840, 320, (255, 130, 165), (255, 225, 135)),
        (22.25, 22.85, 540, 250, (255, 228, 125), (135, 205, 255)),
        (22.90, 23.50, 210, 450, (255, 195, 90), (255, 240, 195)),
        (23.25, 23.85, 870, 430, (255, 220, 110), (255, 145, 170)),
        (23.85, 24.45, 540, 300, (255, 232, 140), (255, 255, 240)),
    ]
    bursts: list[FireworkBurst] = []
    for t_l, t_b, x, y, ca, cb in schedule:
        n_sparks = 54
        angles = np.linspace(0, 2 * math.pi, n_sparks, endpoint=False) + rng.uniform(-0.08, 0.08, n_sparks)
        ring = rng.choice([0.55, 0.85, 1.0], size=n_sparks, p=[0.25, 0.35, 0.40])
        speeds = ring * rng.uniform(210.0, 320.0, n_sparks)
        use_b = rng.random(n_sparks) > 0.55
        twinkle = rng.uniform(0.0, 2.0 * math.pi, n_sparks)
        bursts.append(
            FireworkBurst(
                t_launch=t_l,
                t_burst=t_b,
                x=float(x),
                y=float(y),
                launch_x=float(x + rng.uniform(-40, 40)),
                color_a=ca,
                color_b=cb,
                angles=angles,
                speeds=speeds,
                use_b=use_b,
                twinkle_phase=twinkle,
                n_sparks=n_sparks,
            )
        )
    return bursts


def draw_fireworks(
    canvas: np.ndarray,
    t: float,
    bursts: list[FireworkBurst],
    spark_sprites: dict[tuple[int, int, int], list[np.ndarray]],
    flash_sprite: np.ndarray,
) -> None:
    """Render tracer launches, radial sparks with trails, and initial bloom flash."""
    for fw in bursts:
        if t < fw.t_launch or t > fw.t_burst + 2.35:
            continue
        if t < fw.t_burst:
            u = (t - fw.t_launch) / max(1e-4, fw.t_burst - fw.t_launch)
            u_e = ease_out_cubic(u)
            rx = fw.launch_x + (fw.x - fw.launch_x) * u_e
            ry = HEIGHT * 0.92 + (fw.y - HEIGHT * 0.92) * u_e
            sp = spark_sprites[fw.color_a][1]
            stamp_additive(canvas, sp, rx, ry, gain=0.9)
            # Subtle trail dots
            for k in range(1, 4):
                uk = max(0.0, u - k * 0.04)
                uek = ease_out_cubic(uk)
                tx = fw.launch_x + (fw.x - fw.launch_x) * uek
                ty = HEIGHT * 0.92 + (fw.y - HEIGHT * 0.92) * uek
                stamp_additive(canvas, spark_sprites[fw.color_a][0], tx, ty, gain=0.45 * (1.0 - k * 0.25))
            continue

        dt = t - fw.t_burst
        # Burst bloom flash
        if dt < 0.35:
            fgain = (1.0 - dt / 0.35) ** 2 * 0.65
            stamp_additive(canvas, flash_sprite, fw.x, fw.y, gain=fgain)

        # Sparks with drag + gravity + short trailing dot
        drag_k = 1.65
        factor = (1.0 - math.exp(-drag_k * dt)) / drag_k
        gravity = 92.0 * dt * dt
        fade = max(0.0, 1.0 - (dt / 2.2) ** 1.35)
        if fade <= 0.01:
            continue

        dt_prev = max(0.0, dt - 0.055)
        factor_prev = (1.0 - math.exp(-drag_k * dt_prev)) / drag_k
        grav_prev = 92.0 * dt_prev * dt_prev

        for i in range(fw.n_sparks):
            vx = math.cos(fw.angles[i]) * fw.speeds[i]
            vy = math.sin(fw.angles[i]) * fw.speeds[i]
            sx = fw.x + vx * factor
            sy = fw.y + vy * factor + gravity
            px = fw.x + vx * factor_prev
            py = fw.y + vy * factor_prev + grav_prev

            col = fw.color_b if fw.use_b[i] else fw.color_a
            twinkle = 0.65 + 0.35 * math.sin(t * 18.0 + fw.twinkle_phase[i])
            g = fade * twinkle * 0.90
            stamp_additive(canvas, spark_sprites[col][1], sx, sy, gain=g)
            stamp_additive(canvas, spark_sprites[col][0], px, py, gain=g * 0.45)


def build_confetti_bank(seed: int = 99) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    n = 75
    return {
        "x0": rng.uniform(40, WIDTH - 40, n),
        "y0": rng.uniform(-HEIGHT, HEIGHT, n),
        "vy": rng.uniform(135, 250, n),
        "sway_amp": rng.uniform(22, 65, n),
        "sway_freq": rng.uniform(1.2, 2.6, n),
        "phase": rng.uniform(0, 2 * math.pi, n),
        "spin_freq": rng.uniform(3.5, 8.5, n),
        "size": rng.uniform(9, 17, n),
        "color_idx": rng.integers(0, 4, n),
    }


def draw_confetti(canvas: np.ndarray, t: float, bank: dict[str, np.ndarray], strength: float) -> None:
    if strength <= 0.01:
        return
    palette = [
        np.array([0.98, 0.83, 0.38], dtype=np.float32),  # champagne gold
        np.array([1.00, 0.96, 0.85], dtype=np.float32),  # warm ivory
        np.array([0.96, 0.42, 0.52], dtype=np.float32),  # festive rose crimson
        np.array([0.52, 0.78, 1.00], dtype=np.float32),  # royal sky accent
    ]
    n = len(bank["x0"])
    for i in range(n):
        y = (bank["y0"][i] + bank["vy"][i] * t) % (HEIGHT + 80) - 40
        x = bank["x0"][i] + math.sin(t * bank["sway_freq"][i] + bank["phase"][i]) * bank["sway_amp"][i]
        tilt = math.cos(t * bank["spin_freq"][i] + bank["phase"][i])
        w = max(2, int(round(bank["size"][i])))
        h = max(1, int(round(bank["size"][i] * 0.62 * abs(tilt))))
        if h == 0:
            h = 1
        x0 = max(0, int(x - w // 2))
        x1 = min(WIDTH, x0 + w)
        y0 = max(0, int(y - h // 2))
        y1 = min(HEIGHT, y0 + h)
        if x1 <= x0 or y1 <= y0:
            continue
        col = palette[bank["color_idx"][i]]
        # Specular shimmer when ribbon is tilted toward viewer
        sheen = 1.0 + 0.35 * max(0.0, abs(tilt) - 0.6)
        a = strength * (0.55 + 0.35 * abs(tilt))
        canvas[y0:y1, x0:x1] = canvas[y0:y1, x0:x1] * (1.0 - a) + np.clip(col * sheen, 0.0, 1.0) * a


# ---------------------------------------------------------------------------
# Main Render Pipeline
# ---------------------------------------------------------------------------


def render_video(photo_path: Path, output_path: Path, save_preview: bool = True) -> None:
    t_start = time.time()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)

    print(f"[1/4] Preparing portrait assets and typography from {photo_path.name}...")
    hero_rgb, close_rgb = prepare_portrait_crops(photo_path)
    backdrop = build_backdrop()

    # Frame masks
    hero_mask, hero_bezel, hero_shad = build_rounded_frame_assets(700, 860, radius=42, arch_top=True)
    close_mask, close_bezel, close_shad = build_rounded_frame_assets(620, 680, radius=38, arch_top=False)
    finale_mask, finale_bezel, finale_shad = build_rounded_frame_assets(560, 680, radius=36, arch_top=True)

    # Pre-rendered typography sprites
    txt_kicker = render_metallic_text_sprite(["A SPECIAL CELEBRATION"], FONT_SANS_BOLD, 30, "champagne", letter_spacing=9, glow_strength=0.25)
    txt_celebrating = render_metallic_text_sprite(["Celebrating"], FONT_SCRIPT, 118, "champagne", glow_strength=0.35)
    txt_name_hero = render_metallic_text_sprite(["DEEP SHAH"], FONT_DISPLAY, 108, "gold", letter_spacing=8, glow_strength=0.58)
    txt_happy_bday = render_metallic_text_sprite(["HAPPY", "BIRTHDAY"], FONT_DISPLAY, 106, "gold", letter_spacing=7, line_gap=14, glow_strength=0.55)
    txt_happy_bday_1line = render_metallic_text_sprite(["HAPPY BIRTHDAY"], FONT_DISPLAY, 86, "gold", letter_spacing=5, glow_strength=0.55)
    txt_name_banner = render_metallic_text_sprite(["DEEP SHAH"], FONT_DISPLAY, 82, "gold", letter_spacing=8, glow_strength=0.50)

    txt_wishing = render_metallic_text_sprite(["Wishing You"], FONT_SCRIPT, 106, "champagne", glow_strength=0.32)
    txt_wish_body = render_metallic_text_sprite(
        ["Endless Joy, Good Health,", "& Shining Milestones Ahead"],
        FONT_SERIF_ITAL,
        44,
        "ivory",
        line_gap=18,
        glow_strength=0.22,
    )
    txt_cheers = render_metallic_text_sprite(["Cheers to a Wonderful Year!"], FONT_SERIF_BOLD, 48, "gold", glow_strength=0.36)
    txt_warm_always = render_metallic_text_sprite(["Warmest Wishes Always"], FONT_SERIF_ITAL, 42, "champagne", glow_strength=0.28)

    divider_sprite = build_ornamental_divider(660)
    cake_rgba, candle_tips = build_cake_illustration(350)

    # Particle & Glow sprite banks
    fireworks = generate_fireworks()
    confetti_bank = build_confetti_bank()

    fw_colors = set()
    for fw in fireworks:
        fw_colors.add(fw.color_a)
        fw_colors.add(fw.color_b)
    spark_sprites = {
        col: [make_glow_sprite(20, col, 3.2), make_glow_sprite(38, col, 2.5)]
        for col in fw_colors
    }
    flash_sprite = make_glow_sprite(280, (255, 224, 140), core_sharpness=1.2)
    halo_portrait_sprite = make_glow_sprite(960, (245, 190, 75), core_sharpness=0.8)
    candle_glow_sprite = make_glow_sprite(76, (255, 195, 70), core_sharpness=2.2)
    candle_core_sprite = make_glow_sprite(30, (255, 248, 210), core_sharpness=3.0)

    # Ambient bokeh + rising golden embers
    rng = np.random.default_rng(77)
    n_bokeh = 18
    bokeh_x = rng.uniform(40, WIDTH - 40, n_bokeh)
    bokeh_y = rng.uniform(60, HEIGHT - 60, n_bokeh)
    bokeh_vx = rng.uniform(-14, 14, n_bokeh)
    bokeh_vy = rng.uniform(-22, -8, n_bokeh)
    bokeh_sprites = [
        make_glow_sprite(int(sz), col, core_sharpness=0.55)
        for sz, col in zip(
            rng.integers(140, 290, n_bokeh),
            [(248, 196, 85), (255, 155, 125), (125, 175, 255), (255, 232, 165)] * 5,
        )
    ]

    n_embers = 55
    ember_x = rng.uniform(30, WIDTH - 30, n_embers)
    ember_y0 = rng.uniform(0, HEIGHT, n_embers)
    ember_vy = rng.uniform(35, 95, n_embers)
    ember_phase = rng.uniform(0, 2 * math.pi, n_embers)
    ember_sprite_sm = make_glow_sprite(16, (255, 224, 128), core_sharpness=2.8)
    ember_sprite_lg = make_glow_sprite(26, (255, 200, 90), core_sharpness=2.4)

    # Step 2: Synthesize synchronized audio
    wav_path = SCRATCH_DIR / "birthday_audio.wav"
    fw_audio_events = [(fw.t_burst, (fw.x / WIDTH) * 1.6 - 0.8) for fw in fireworks]
    print(f"[2/4] Synthesizing stereo celebration soundtrack ({len(fw_audio_events)} firework accents)...", flush=True)
    build_soundtrack(wav_path, fw_audio_events)

    # Step 3: Spawn FFmpeg rawvideo -> H.264 MP4 muxer
    print(f"[3/4] Rendering {TOTAL_FRAMES} frames (1080x1920 @ {FPS}fps) and encoding MP4...", flush=True)
    ffmpeg_log = SCRATCH_DIR / "ffmpeg.log"
    ffmpeg_cmd = [
        "ffmpeg",
        "-y",
        "-loglevel", "warning",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "rgb24",
        "-s", f"{WIDTH}x{HEIGHT}",
        "-r", str(FPS),
        "-i", "-",
        "-i", str(wav_path),
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "17",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-shortest",
        "-movflags", "+faststart",
        str(output_path),
    ]
    log_fh = open(ffmpeg_log, "wb")
    proc = subprocess.Popen(
        ffmpeg_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=log_fh,
    )

    preview_times = {1.8, 5.5, 9.2, 13.8, 18.8, 23.6}
    preview_frames: list[tuple[float, np.ndarray]] = []
    preview_frame_indices = {int(round(pt * FPS)): pt for pt in preview_times}

    try:
        for f_idx in range(TOTAL_FRAMES):
            t = f_idx / FPS
            canvas = backdrop.copy()

            # --- Global ambient bokeh ---
            for i in range(n_bokeh):
                bx = (bokeh_x[i] + bokeh_vx[i] * t) % (WIDTH + 200) - 100
                by = (bokeh_y[i] + bokeh_vy[i] * t) % (HEIGHT + 200) - 100
                pulse = 0.09 + 0.06 * math.sin(t * 1.4 + i)
                stamp_additive(canvas, bokeh_sprites[i], bx, by, gain=pulse)

            # --- Rising golden embers ---
            for i in range(n_embers):
                ex = ember_x[i] + math.sin(t * 1.3 + ember_phase[i]) * 24.0
                ey = (ember_y0[i] - ember_vy[i] * t) % (HEIGHT + 40) - 20
                tw = 0.28 + 0.35 * (0.5 + 0.5 * math.sin(t * 4.5 + ember_phase[i]))
                sp = ember_sprite_lg if (i % 3 == 0) else ember_sprite_sm
                stamp_additive(canvas, sp, ex, ey, gain=tw)

            # --- Global envelope (fade in from black / fade out at end) ---
            master_fade = envelope(t, 0.0, 0.65, DURATION_SEC - 1.2, DURATION_SEC)

            # ===================================================================
            # ACT 1 (0.0s .. 4.3s): Grand Opening Title Reveal
            # ===================================================================
            a1_env = envelope(t, 0.25, 0.9, 3.6, 4.35)
            if a1_env > 0.005:
                u_k = ease_out_cubic((t - 0.35) / 0.85)
                u_c = ease_out_cubic((t - 0.80) / 0.90)
                u_n = ease_out_back((t - 1.25) / 0.95, s=1.1)

                stamp_additive(canvas, halo_portrait_sprite, WIDTH * 0.5, HEIGHT * 0.48, gain=0.22 * a1_env)
                stamp_rgba(canvas, txt_kicker, WIDTH * 0.5, 680 + (1.0 - u_k) * 28, opacity=a1_env * smoothstep(0.35, 0.95, t))
                stamp_rgba(canvas, divider_sprite, WIDTH * 0.5, 745, opacity=a1_env * smoothstep(0.55, 1.15, t))
                stamp_rgba(canvas, txt_celebrating, WIDTH * 0.5, 865 + (1.0 - u_c) * 32, opacity=a1_env * smoothstep(0.75, 1.35, t))
                stamp_rgba(canvas, txt_name_hero, WIDTH * 0.5, 1020 + (1.0 - u_n) * 38, opacity=a1_env * smoothstep(1.15, 1.75, t))
                stamp_rgba(canvas, divider_sprite, WIDTH * 0.5, 1140, opacity=a1_env * smoothstep(1.30, 1.90, t))

            # ===================================================================
            # ACT 2 (3.9s .. 11.2s): Hero Uniform Portrait + HAPPY BIRTHDAY
            # ===================================================================
            a2_env = envelope(t, 3.9, 4.75, 10.45, 11.35)
            if a2_env > 0.005:
                u_hd = ease_out_cubic((t - 4.0) / 0.95)
                u_fr = ease_out_cubic((t - 4.2) / 1.1)
                u_nm = ease_out_cubic((t - 4.7) / 0.9)
                zoom_a2 = 1.00 + 0.075 * clamp01((t - 4.0) / 7.2)
                sweep_a2 = (t - 6.2) / 1.25 if 6.2 <= t <= 7.8 else -1.0

                stamp_additive(canvas, halo_portrait_sprite, WIDTH * 0.5, 975, gain=0.26 * a2_env)
                stamp_rgba(canvas, txt_happy_bday, WIDTH * 0.5, 290 + (1.0 - u_hd) * 35, opacity=a2_env * smoothstep(3.95, 4.65, t))
                composite_portrait_card(
                    canvas,
                    hero_rgb,
                    hero_mask,
                    hero_bezel,
                    hero_shad,
                    cx=WIDTH * 0.5,
                    cy=975 + (1.0 - u_fr) * 45,
                    zoom=zoom_a2,
                    opacity=a2_env,
                    sweep_phase=sweep_a2,
                )
                stamp_rgba(canvas, divider_sprite, WIDTH * 0.5, 1485, opacity=a2_env * smoothstep(4.5, 5.2, t))
                stamp_rgba(canvas, txt_name_banner, WIDTH * 0.5, 1585 + (1.0 - u_nm) * 28, opacity=a2_env * smoothstep(4.65, 5.35, t))

            # ===================================================================
            # ACT 3 (10.7s .. 17.5s): Close-Up Portrait + Heartfelt Wishes
            # ===================================================================
            a3_env = envelope(t, 10.65, 11.5, 16.7, 17.55)
            if a3_env > 0.005:
                u_p3 = ease_out_cubic((t - 10.75) / 1.0)
                u_w3 = ease_out_cubic((t - 11.45) / 1.0)
                zoom_a3 = 1.06 - 0.05 * clamp01((t - 10.7) / 6.8)  # gentle reverse Ken Burns
                sweep_a3 = (t - 13.0) / 1.25 if 13.0 <= t <= 14.6 else -1.0

                stamp_additive(canvas, halo_portrait_sprite, WIDTH * 0.5, 675, gain=0.24 * a3_env)
                stamp_rgba(canvas, txt_name_banner, WIDTH * 0.5, 215, opacity=a3_env * smoothstep(10.7, 11.35, t))
                composite_portrait_card(
                    canvas,
                    close_rgb,
                    close_mask,
                    close_bezel,
                    close_shad,
                    cx=WIDTH * 0.5,
                    cy=685 + (1.0 - u_p3) * 40,
                    zoom=zoom_a3,
                    opacity=a3_env,
                    sweep_phase=sweep_a3,
                )
                stamp_rgba(canvas, divider_sprite, WIDTH * 0.5, 1110, opacity=a3_env * smoothstep(11.1, 11.8, t))
                stamp_rgba(canvas, txt_wishing, WIDTH * 0.5, 1235 + (1.0 - u_w3) * 30, opacity=a3_env * smoothstep(11.3, 12.0, t))
                stamp_rgba(canvas, txt_wish_body, WIDTH * 0.5, 1430 + (1.0 - u_w3) * 30, opacity=a3_env * smoothstep(11.65, 12.4, t))

            # ===================================================================
            # ACT 4 (16.9s .. 21.8s): Birthday Cake Candlelit Celebration
            # ===================================================================
            a4_env = envelope(t, 16.9, 17.7, 21.1, 21.85)
            if a4_env > 0.005:
                u_c4 = ease_out_back((t - 17.0) / 0.9, s=1.0)
                cake_cx = WIDTH * 0.5
                cake_cy = 1235 + (1.0 - u_c4) * 35

                stamp_additive(canvas, halo_portrait_sprite, WIDTH * 0.5, 635, gain=0.20 * a4_env)
                stamp_rgba(canvas, txt_happy_bday_1line, WIDTH * 0.5, 200, opacity=a4_env * smoothstep(16.95, 17.55, t))
                composite_portrait_card(
                    canvas,
                    hero_rgb,
                    finale_mask,
                    finale_bezel,
                    finale_shad,
                    cx=WIDTH * 0.5,
                    cy=665,
                    zoom=1.03 + 0.03 * clamp01((t - 16.9) / 4.8),
                    opacity=a4_env,
                    sweep_phase=(t - 18.4) / 1.1 if 18.4 <= t <= 19.9 else -1.0,
                )

                # Celebration cake + flickering candle flames
                stamp_rgba(canvas, cake_rgba, cake_cx, cake_cy, opacity=a4_env)
                for c_idx, (ox, oy) in enumerate(candle_tips):
                    flicker_x = math.sin(t * 17.0 + c_idx * 2.1) * 2.0
                    flicker_y = math.cos(t * 21.0 + c_idx * 1.4) * 2.2
                    flicker_g = (0.85 + 0.22 * math.sin(t * 23.0 + c_idx * 1.7)) * a4_env
                    fx = cake_cx + ox + flicker_x
                    fy = cake_cy + oy + flicker_y
                    stamp_additive(canvas, candle_glow_sprite, fx, fy, gain=0.75 * flicker_g)
                    stamp_additive(canvas, candle_core_sprite, fx, fy + 2, gain=1.05 * flicker_g)

                stamp_rgba(canvas, txt_cheers, WIDTH * 0.5, 1525, opacity=a4_env * smoothstep(17.5, 18.2, t))
                stamp_rgba(canvas, txt_name_banner, WIDTH * 0.5, 1645, opacity=a4_env * smoothstep(17.8, 18.5, t))

            # ===================================================================
            # ACT 5 (21.2s .. 26.5s): Grand Finale Portrait Crest + Fireworks
            # ===================================================================
            a5_env = envelope(t, 21.2, 22.0, DURATION_SEC - 1.2, DURATION_SEC)
            if a5_env > 0.005:
                u_f5 = ease_out_cubic((t - 21.3) / 1.0)
                zoom_a5 = 1.02 + 0.06 * clamp01((t - 21.2) / 5.2)
                sweep_a5 = (t - 22.9) / 1.3 if 22.9 <= t <= 24.5 else -1.0

                stamp_additive(canvas, halo_portrait_sprite, WIDTH * 0.5, 835, gain=0.30 * a5_env)
                composite_portrait_card(
                    canvas,
                    hero_rgb,
                    hero_mask,
                    hero_bezel,
                    hero_shad,
                    cx=WIDTH * 0.5,
                    cy=820 + (1.0 - u_f5) * 35,
                    zoom=zoom_a5,
                    opacity=a5_env,
                    sweep_phase=sweep_a5,
                )
                stamp_rgba(canvas, txt_happy_bday_1line, WIDTH * 0.5, 235, opacity=a5_env * smoothstep(21.3, 22.0, t))
                stamp_rgba(canvas, divider_sprite, WIDTH * 0.5, 1340, opacity=a5_env * smoothstep(21.5, 22.2, t))
                stamp_rgba(canvas, txt_name_hero, WIDTH * 0.5, 1455, opacity=a5_env * smoothstep(21.6, 22.3, t))
                stamp_rgba(canvas, txt_warm_always, WIDTH * 0.5, 1595, opacity=a5_env * smoothstep(22.0, 22.7, t))

            # --- Foreground Celebratory Fireworks & Confetti ---
            draw_fireworks(canvas, t, fireworks, spark_sprites, flash_sprite)

            confetti_strength = (
                0.78 * envelope(t, 4.0, 4.8, 10.6, 11.4)
                + 0.45 * envelope(t, 11.0, 12.0, 17.0, 17.8)
                + 0.92 * envelope(t, 17.4, 18.2, DURATION_SEC - 1.2, DURATION_SEC)
            )
            draw_confetti(canvas, t, confetti_bank, min(1.0, confetti_strength))

            # Apply master fade & convert to RGB24
            if master_fade < 0.999:
                canvas *= master_fade
            rgb_u8 = np.clip(canvas * 255.0, 0.0, 255.0).astype(np.uint8)

            if save_preview and f_idx in preview_frame_indices:
                preview_frames.append((preview_frame_indices[f_idx], rgb_u8.copy()))

            assert proc.stdin is not None
            proc.stdin.write(rgb_u8.tobytes())

            if (f_idx + 1) % 150 == 0 or f_idx == TOTAL_FRAMES - 1:
                elapsed = time.time() - t_start
                print(f"    Rendered {f_idx + 1}/{TOTAL_FRAMES} frames ({elapsed:.1f}s)...", flush=True)
    finally:
        if proc.stdin:
            proc.stdin.close()

    ret = proc.wait()
    log_fh.close()
    if ret != 0:
        err_text = ffmpeg_log.read_text(encoding="utf-8", errors="replace") if ffmpeg_log.exists() else ""
        raise RuntimeError(f"FFmpeg exited with code {ret}:\n{err_text}")

    # Step 4: Save 3x2 visual contact sheet for instant QA verification
    if save_preview and preview_frames:
        print("[4/4] Building contact sheet preview...")
        preview_frames.sort(key=lambda item: item[0])
        cols, rows = 3, 2
        tw, th = 360, 640
        sheet = Image.new("RGB", (cols * tw, rows * th), (12, 14, 24))
        sdraw = ImageDraw.Draw(sheet)
        badge_font = ImageFont.truetype(FONT_SANS_BOLD, 22)
        for idx, (pt, frame_arr) in enumerate(preview_frames[:6]):
            r_i, c_i = divmod(idx, cols)
            thumb = Image.fromarray(frame_arr).resize((tw, th), Image.Resampling.LANCZOS)
            sheet.paste(thumb, (c_i * tw, r_i * th))
            sdraw.rectangle([c_i * tw + 8, r_i * th + 8, c_i * tw + 115, r_i * th + 40], fill=(0, 0, 0))
            sdraw.text((c_i * tw + 16, r_i * th + 12), f"t = {pt:.1f}s", fill=(255, 225, 130), font=badge_font)
        sheet_path = SCRATCH_DIR / "contact_sheet.png"
        sheet.save(sheet_path)
        print(f"Saved contact sheet: {sheet_path}")

    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"Done! Created {output_path} ({size_mb:.2f} MB) in {time.time() - t_start:.1f}s.")


def remux_audio_only(output_path: Path) -> None:
    """Regenerate the soundtrack WAV and remux into existing MP4 video stream without re-rendering frames."""
    if not output_path.exists():
        raise FileNotFoundError(f"Cannot remux missing video: {output_path}")
    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    fireworks = generate_fireworks()
    wav_path = SCRATCH_DIR / "birthday_audio.wav"
    fw_audio_events = [(fw.t_burst, (fw.x / WIDTH) * 1.6 - 0.8) for fw in fireworks]
    print(f"[1/2] Synthesizing corrected C-Major soundtrack ({len(fw_audio_events)} firework accents)...", flush=True)
    build_soundtrack(wav_path, fw_audio_events)

    tmp_out = output_path.with_suffix(".remux.mp4")
    cmd = [
        "ffmpeg", "-y", "-loglevel", "warning",
        "-i", str(output_path),
        "-i", str(wav_path),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k",
        "-shortest",
        "-movflags", "+faststart",
        str(tmp_out),
    ]
    print("[2/2] Remuxing video stream with corrected audio...", flush=True)
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg remux failed:\n{res.stderr}")
    tmp_out.replace(output_path)
    print(f"Done! Updated audio in {output_path} ({output_path.stat().st_size / (1024 * 1024):.2f} MB).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate Birthday Celebration Video for Deep Shah.")
    parser.add_argument("--photo", type=Path, default=DEFAULT_PHOTO, help="Path to portrait photo.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output MP4 file path.")
    parser.add_argument("--no-preview", action="store_true", help="Skip contact sheet preview generation.")
    parser.add_argument("--audio-only", action="store_true", help="Regenerate soundtrack and remux into existing MP4.")
    args = parser.parse_args()
    if args.audio_only:
        remux_audio_only(args.output)
    else:
        render_video(args.photo, args.output, save_preview=not args.no_preview)


if __name__ == "__main__":
    main()
